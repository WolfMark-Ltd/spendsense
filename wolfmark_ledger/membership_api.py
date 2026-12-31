"""Composition layer for the membership endpoints.

Keeps the FastAPI module thin and lets the whole payload be tested without a
server. Everything here is read-only except the three write paths, which go
through :mod:`wolfmark_ledger.membership_store` (validated, locked, revisioned).

The four numbers a card shows are never summed: subscription fee, provider
account usage, observed inference and theoretical API-equivalent value.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Mapping, Optional

from . import discovery
from . import membership as mem
from . import membership_live as live
from . import membership_store as store
from . import news as news_mod

CATALOGUE_PATH = Path(__file__).resolve().parent.parent / "catalogue" / "plans.json"


def plans_path() -> Path:
    return CATALOGUE_PATH


def _with_metered_plans(book: Mapping[str, Any]) -> dict[str, Any]:
    """Add local metering capabilities *after* feed validation and selection.

    Keep the validated catalogue intact. A published entry supersedes its
    built-in fallback, including when the publisher retires it.
    """
    from .token_pass import PLANS

    names = {
        "commandcode.moat-monthly": ("MOAT Monthly", 10, "month"),
        "commandcode.moat-annual": ("MOAT Annual", 60, "year"),
        "vercel.token-pass-basic": ("Token Pass Basic", PLANS["vercel.token-pass-basic"]["monthly_usd"], "month"),
        "vercel.token-pass-plus": ("Token Pass Plus", PLANS["vercel.token-pass-plus"]["monthly_usd"], "month"),
        "vercel.token-pass-legacy": ("Token Pass Legacy", None, "month"),
    }
    additions = []
    existing = mem.plan_index(book)
    for key, (name, amount, period) in names.items():
        if key in existing:
            continue
        family = mem.METERED_PLANS[key]
        vercel = family == "vercel"
        terms = PLANS.get(key)
        windows = []
        if terms:
            windows.append({"id": "monthly", "label": "Monthly", "kind": "calendar", "scope": "account"})
            if terms["window_hours"]:
                hours = terms["window_hours"]
                windows.append({"id": "five-hour", "label": f"{hours}h", "duration_minutes": hours * 60,
                                "kind": "first_request", "scope": "account"})
        additions.append({
            "id": key, "provider_family": family, "route_slugs": [family], "name": name,
            "kind": "credits" if vercel else "subscription", "access": {"provider_api": True},
            "price": {"amount": amount, "currency": "USD", "period": period},
            "entitlements": {"windows": windows},
            "verification": {"status": "verified" if amount is not None else "unverified",
                             "checked_at": "2026-12-30",
                             "source_id": "vercel-token-pass" if vercel else "commandcode-moat"},
        })
    if not additions:
        return dict(book)
    local = mem.load_plan_catalogue({"catalogue_version": "metered-2026-12-30", "plans": additions})
    sources = list(book.get("sources") or [])
    for key, url in (("vercel-token-pass", "https://vercel.com/docs/ai-gateway/token-pass"),
                     ("commandcode-moat", "https://commandcode.ai/pricing")):
        if not any(source.get("id") == key for source in sources):
            sources.append({"id": key, "url": url, "retrieved_at": "2026-12-30"})
    return {**book, "sources": sources, "local_plan_ids": [p["id"] for p in additions],
            "plans": [*book["plans"], *local["plans"]]}


def load_plans(path: Optional[Path | str] = None) -> dict[str, Any]:
    book = mem.load_plan_catalogue(Path(path) if path else plans_path())
    return book if path else _with_metered_plans(book)


def _select_book(catalogue, settings: Mapping[str, Any],
                 central: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    """One catalogue-selection rule for every read path.

    An explicitly supplied catalogue always wins. Otherwise the validated
    live catalogue is used when Live Updates is enabled and cached —
    unless it is proven older than the bundled copy, in which case the
    bundled catalogue is served so Live Updates can never downgrade the
    plans. Returns ``(book, source)``.
    """
    if catalogue is not None:
        return catalogue, "bundled"
    book = central.get("book")
    if (settings.get("live_updates") is True and isinstance(book, dict)
            and book.get("plans")):
        try:
            bundled = load_plans()
        except Exception:
            # A broken bundled file must not take Live Updates down with
            # it: serve the validated live copy, as before the guard.
            return book, "live"
        if live.central_is_stale(book, bundled):
            return bundled, "bundled"
        return book, "live"
    return load_plans(), "bundled"


def _live_held_back(settings: Mapping[str, Any],
                    central: Mapping[str, Any]) -> bool:
    """Whether the staleness guard held a live copy back for this read."""
    book = central.get("book")
    if not (settings.get("live_updates") is True
            and isinstance(book, dict) and book.get("plans")):
        return False
    try:
        return live.central_is_stale(book, load_plans())
    except Exception:
        return False


def active_catalogue(catalogue: Optional[Mapping[str, Any]] = None, *,
                     data_dir: Optional[Path | str] = None) -> tuple[dict[str, Any], str]:
    """The catalogue account cards, fees and plan choices resolve against.

    Explicit catalogue wins; else the validated live catalogue when Live
    Updates is enabled and cached, unless it is proven older than the
    bundled copy; else the bundled catalogue. Corrupt or missing settings
    and caches fall back to bundled, never raise.
    """
    settings = news_mod.load_settings(news_mod.settings_path(data_dir))
    central = live.load_cache(live.cache_path(data_dir))
    book, source = _select_book(catalogue, settings, central)
    # Keep the live feed's reported totals separate from local capabilities.
    return (_with_metered_plans(book) if source == "live" else book), source


def _plan_for(account: Mapping[str, Any], catalogue: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    plan_id = str(account.get("plan_id") or "").strip()
    if not plan_id:
        return None
    return mem.plan_index(catalogue).get(plan_id)


def account_card(account: Mapping[str, Any], catalogue: Mapping[str, Any],
                 snapshot: Optional[Mapping[str, Any]] = None, *, at: Any = None,
                 probe: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """One account, with its plan, effective fee and quota rows resolved.

    ``probe`` is the outcome of this request's ``hermes usage`` read for the
    account's family, when one was made. Only its state and public reason are
    published: the pane must be able to tell "Hermes has no reading for this
    route" from "the read failed" without guessing, and neither is zero usage.
    """
    family = str(account.get("family") or "")
    # A Nous Portal reading has no verifiable account identity and the
    # same default slot can be an API-key membership, so it is never
    # attached to a membership card: accounts_payload publishes it
    # separately as the active profile's Portal balance. Only the
    # usage-window marker survives, so the card does not claim that no
    # windows exist while the Portal reading shows a large-model one.
    nous_window = bool(snapshot and discovery.canonical_provider(family) == "nous"
                       and snapshot.get("usage_window"))
    if discovery.canonical_provider(family) == "nous":
        snapshot = None
    custom = mem.custom_plan_view(account)
    selection = mem.plan_at(account, at)
    selected_id = str(selection.get("plan_id") or "")
    plan = custom if custom and custom.get("id") == selected_id else _plan_for(selection, catalogue)
    if plan and selected_id in mem.METERED_PLANS:
        start = selection["plan_effective_from"]
        plan = {**plan, "effective": {"effective_from": start},
                "billing_cycle": {**(plan.get("billing_cycle") or {}), "anchor_day": mem.metered_anchor(selection)[0]}}
    native = mem.native_usage(snapshot, account, at=at)
    fee = mem.resolve_fee(account, catalogue, at=at)
    arrangement = str(account.get("route_arrangement") or mem.billing_arrangement(account))
    if arrangement == "subscription" and plan and plan.get("billing_arrangement") == "free_tier":
        arrangement = "free_tier"
        price = plan.get("price") or {}
        known_free = (isinstance(price.get("amount"), (int, float))
                      and not isinstance(price.get("amount"), bool)
                      and price.get("amount") == 0)
        fee = {**fee, "basis": "free_tier",
               "effective": {"amount": 0 if known_free else None,
                             "currency": price.get("currency") if known_free else None,
                             "period": price.get("period") if known_free else None,
                             "billing_cycle": None,
                             "source": "free_tier" if known_free else "none"}}
    quota = mem.quota_view(account, native, plan if arrangement in {"subscription", "free_tier"} else None, at=at)
    if nous_window:
        quota = {**quota, "provider_usage_window": True}
    # Nous Portal OAuth uses its Hermes subscription; separate API keys use
    # metered credits. An account slot does not establish which credential it has.
    eligible, excluded = mem.selectable_plans(catalogue, family, requires_api=family != "nous")
    if custom and not account.get("plan_effective_from"):
        eligible = [*eligible, custom]
    # One snapshot serves a whole family: plan guidance must not read another
    # account's label, nor an anonymous reading's. native_usage already made
    # the identity call above.
    plan_snapshot = (None if native.get("state") in ("identity_mismatch", "identity_unverified")
                     else snapshot)
    reconfirmation = mem.plan_reconfirmation(account, catalogue, plan_snapshot)
    proposal = mem.propose_plan(plan_snapshot, catalogue, str(account.get("family") or ""))
    blocked = {p["id"] for p in excluded}
    if proposal and proposal.get("plan_id") in blocked:
        # Never propose a plan the route cannot use: Go is a real plan, but it
        # carries no Provider API access.
        proposal = {**proposal, "plan_id": None, "confidence": "blocked", "blocked_plan_id": proposal["plan_id"],
                    "reason": "the suggested plan does not cover this route"}
    return {
        **dict(account),
        "plan": plan if arrangement in {"subscription", "free_tier"} else None,
        "effective_arrangement": arrangement,
        "fee": ({**fee, "basis": arrangement,
                 "effective": {"amount": None, "currency": None, "period": None,
                               "billing_cycle": None, "source": "none"}}
                if arrangement in {"included", "no_plan", "invalid", "mixed"} else fee),
        "quota": quota,
        "plan_proposal": proposal,
        "plan_reconfirmation": reconfirmation,
        # The pane renders these directly, so eligibility is decided once, here.
        "plan_choices": eligible,
        "excluded_plans": [{"id": p["id"], "name": p.get("name"), "reasons": p["eligibility"]["reasons"]}
                           for p in excluded],
        "cycle": mem.cycle_bounds(account, plan, at=at),
        "native_state": native.get("state"),
        # Additive: absent when this request made no provider read at all, so
        # an older pane keeps working and a new one can name the reason.
        "native_probe": ({"state": str(probe.get("state") or ""),
                          "reason": str(probe.get("reason") or "")}
                         if probe is not None else None),
    }


def accounts_payload(*, native: bool = False, path: Optional[Path | str] = None,
                     catalogue: Optional[Mapping[str, Any]] = None,
                     home: Optional[Path | str] = None, at: Any = None,
                     data_dir: Optional[Path | str] = None,
                     native_snapshots: Optional[Mapping[str, Any]] = None,
                     native_probes: Optional[Mapping[str, Any]] = None,
                     probe_missing: bool = False,
                     probe_deadline: Optional[float] = None,
                     current_record: Optional[bool] = None) -> dict[str, Any]:
    """Stored accounts with quota. ``native`` uses Hermes' own readings.

    ``probe_deadline`` is an absolute monotonic timestamp bounding the
    saved-family probes this call runs itself; callers pass the shared
    request deadline so store lock waits and slow inventory both come out
    of the probe budget. None keeps the default budget.

    ``current_record`` marks whether the resolution argues from the
    current saved record; it defaults to ``at is None`` inside the
    resolver. Current reports that captured their own "now" (weather)
    pass ``at`` with ``current_record=True``; historical callers leave
    it unset and keep history's answer.
    """
    book, _source = active_catalogue(catalogue or None, data_dir=data_dir)
    data = store.load_with_seats(path)
    if data.get("error"):
        # A corrupt store is not "no memberships": say so, and let the caller
        # surface a read error instead of an empty, confident list.
        raise store.StoreUnreadable(str(data["error"]))
    resolved = store.resolve_route_entitlements(data.get("accounts", []), data.get("entitlement_store") or {}, book, at,
                                                current_record=current_record)
    snapshots: dict[str, Any] = {}
    if native_snapshots is not None:
        snapshots = {str(family): snapshot
                     for family, snapshot in dict(native_snapshots).items()}
    notes: list[str] = []
    # A caller that already probed (discovery) passes the outcomes in: the card
    # must still be able to say why a route has no reading.
    probes: dict[str, Any] = dict(native_probes or {}) if native else {}
    if native and (native_snapshots is None or probe_missing):
        families = list(dict.fromkeys(str(account.get("family") or "")
                                      for account in data.get("accounts", []) if account.get("family")
                                      and account["family"] not in probes))
        # Measured here, after the store lock: a contended lock shortens
        # probing instead of pushing the request past the transport limit.
        probe_kwargs = {} if probe_deadline is None else {
            "budget_seconds": max(0.0, probe_deadline - time.monotonic())}
        extra = discovery.probe_providers(families, home=home, **probe_kwargs) if families else {}
        probes.update(extra)
        for family, probe in extra.items():
            snapshots[family] = probe.get("snapshot")
            if probe["state"] == "unavailable":
                notes.append(f"{family}: Hermes reported no account usage.")
            elif probe["state"] == "error":
                notes.append(f"{family}: usage read failed ({probe['reason']}).")
            elif probe["state"] == "unsupported":
                notes.append(f"{family}: {probe.get('reason') or 'Hermes has no usage endpoint for this provider'}.")
    cards = [account_card(a, book, snapshots.get(str(a.get("family") or "")), at=at,
                          probe=probes.get(str(a.get("family") or "")))
             for a in resolved.get("accounts", [])]
    # The Portal reading belongs to the active profile, not to any one
    # membership: published once, unattributed, with its own freshness.
    portal_snapshot = next((snap for fam, snap in snapshots.items()
                            if discovery.canonical_provider(str(fam)) == "nous" and snap), None)
    portal_view = mem.native_usage(portal_snapshot, None, at=at) if portal_snapshot else None
    nous_portal = ({"state": portal_view["state"], "details": portal_view["details"],
                    "source": portal_view["source"], "age_seconds": portal_view["age_seconds"],
                    "usage_window": portal_view["usage_window"],
                    "fetched_at": portal_snapshot.get("fetched_at")}
                   if portal_view else None)
    return {
        "ok": True,
        "catalogue_version": book.get("catalogue_version"),
        "accounts": cards,
        "nous_portal": nous_portal,
        "membership_store": data["membership_store"],
        "seat_store": data["seat_store"],
        "entitlement_store": data["entitlement_store"],
        "store": {"loaded": data.get("loaded"), "error": data.get("error") or "", "path": data.get("path")},
        "native_probe": bool(native),
        "notes": notes,
    }


def fee_summary_payload(*, path: Optional[Path | str] = None,
                        catalogue: Optional[Mapping[str, Any]] = None,
                        data_dir: Optional[Path | str] = None,
                        at: Any = None, current_record: Optional[bool] = None) -> dict[str, Any]:
    """Summarise effective membership fees by currency and billing period.

    ``current_record`` forwards the current-record marking to the
    resolver (defaults to ``at is None`` there); see
    ``accounts_payload``.
    """
    book, _source = active_catalogue(catalogue or None, data_dir=data_dir)
    data = store.load_with_seats(path)
    if data.get("error"):
        raise store.StoreUnreadable(str(data["error"]))
    resolved = store.resolve_route_entitlements(data.get("accounts", []), data.get("entitlement_store") or {}, book, at,
                                                current_record=current_record)
    entries = []
    totals: dict[str, float] = {}
    for account in resolved.get("accounts", []):
        card = account_card(account, book, at=at)
        if card.get("effective_arrangement") not in {"subscription", "free_tier"}:
            continue
        fee = card.get("fee") or {}
        effective = fee.get("effective") or {}
        amount = effective.get("amount")
        if amount is None:
            continue
        currency = str(effective.get("currency") or "").upper()
        period = str(effective.get("period") or "month")
        if not currency:
            continue
        key = f"{currency}/{period}"
        totals[key] = round(totals.get(key, 0.0) + float(amount), 6)
        entries.append({
            "account_id": account.get("id"),
            "label": account.get("label") or account.get("family"),
            "family": account.get("family"),
            "plan_id": mem.plan_at(account, at).get("plan_id"),
            "plan_name": (card.get("plan") or {}).get("name"),
            "amount": float(amount),
            "currency": currency,
            "period": period,
            "basis": fee.get("basis"),
            "source": (effective.get("source") or "none"),
            "allowances": [
                {"id": window.get("id"), "label": window.get("label"),
                 "kind": window.get("kind"), "duration_minutes": window.get("duration_minutes"),
                 "amount": window.get("amount"), "currency": window.get("currency"),
                 "limit": window.get("limit")}
                for window in ((card.get("plan") or {}).get("entitlements") or {}).get("windows", [])
                if isinstance(window, dict)
            ],
            "model_restrictions": ((card.get("plan") or {}).get("entitlements") or {}).get("models") or {},
            "effective_from": ((card.get("plan") or {}).get("effective") or {}).get("effective_from"),
            "effective_to": ((card.get("plan") or {}).get("effective") or {}).get("effective_to"),
            "published": fee.get("published"),
            "provenance": fee.get("provenance") or [],
        })
    return {
        "catalogue_version": book.get("catalogue_version"),
        "fees": entries,
        "totals": [{"currency": key.split("/", 1)[0],
                    "period": key.split("/", 1)[1], "amount": value}
                   for key, value in sorted(totals.items())],
        "totals_by_currency_period": totals,
    }


def plans_payload(catalogue: Optional[Mapping[str, Any]] = None, *,
                  data_dir: Optional[Path | str] = None) -> dict[str, Any]:
    """The sourced plan catalogue, grouped by provider family.

    An explicitly supplied catalogue is always served. Otherwise the
    bundled ``catalogue/plans.json`` is the default; when Live Updates is
    enabled and a validated central catalogue is cached, that copy is
    served instead — unless it is proven older than the bundled copy, in
    which case the bundled copy is served and ``central.held_back`` is
    true. The ``source`` and ``central`` fields say which copy this is
    and how fresh the central one is.
    """
    settings = news_mod.load_settings(news_mod.settings_path(data_dir))
    central = live.load_cache(live.cache_path(data_dir))
    central_book = central.get("book")
    book, source = _select_book(catalogue, settings, central)
    families: dict[str, dict[str, Any]] = {}
    for plan in book.get("plans", []):
        family = str(plan.get("provider_family"))
        block = families.setdefault(family, {"family": family, "plans": []})
        block["plans"].append(plan)
    central_version = central_book.get("catalogue_version") \
        if isinstance(central_book, dict) else None
    central_state = central.get("state")
    if settings.get("live_updates") is not True:
        central_state = "disabled_cached" if central_book else "disabled"
    return {
        "ok": True,
        "source": source,
        "catalogue_version": book.get("catalogue_version"),
        "generated_at": book.get("generated_at"),
        "sources": book.get("sources") or [],
        "central": {
            "state": central_state,
            "fetched_at": central.get("fetched_at") or "",
            "error": central.get("error") or "",
            "catalogue_version": central_version,
            # An explicitly supplied catalogue wins by caller choice, not
            # by the staleness guard: only report a holdback when the
            # selection actually weighed the live copy against bundled.
            "held_back": catalogue is None and _live_held_back(settings, central),
        },
        "families": [families[k] for k in sorted(families)],
        # The values PUT/POST accept. The pane renders from this rather than
        # hard-coding a list that can drift from the model and 422 on save.
        "vocabulary": {
            "override_reasons": list(mem.OVERRIDE_REASONS),
            "currencies": list(mem.CURRENCIES),
            "periods": list(mem.PERIODS),
            "window_scopes": list(mem.WINDOW_SCOPES),
        },
        "totals": {
            "plans": len(book.get("plans") or []),
            "families": len(families),
            "verified": sum(1 for p in book.get("plans") or []
                            if p["price"]["amount"] is not None and p["verification"]["status"] == "verified"),
            "provisional": sum(1 for p in book.get("plans") or []
                               if p["price"]["amount"] is not None and p["verification"]["status"] == "provisional"),
            # A retired plan is kept for existing memberships but is no longer
            # sold. A *priced* retired plan is counted in "plans" and in none of
            # the other totals, so the headline numbers silently fail to add up.
            # Unpriced retired plans stay in "placeholders", which the pane reads
            # as "without a published fee" and must not shrink.
            "retired": sum(1 for p in book.get("plans") or []
                           if p["price"]["amount"] is not None and p["verification"]["status"] == "retired"),
            "placeholders": sum(1 for p in book.get("plans") or [] if p["price"]["amount"] is None),
        },
    }


def refresh_plans_payload(*, data_dir: Optional[Path | str] = None,
                          now: Optional[float] = None,
                          fetch: bool = True) -> dict[str, Any]:
    """User-triggered plans refresh: central fetch if due, then the payload.

    The central feed is fetched only when "SpendSense Live Updates" is
    enabled and the cache is stale; any fetch failure keeps the previous
    cache and is reported in the payload. Stored memberships, fees and
    selections are never altered. Pass ``fetch=False`` for a read-only
    re-render of the currently cached state.
    """
    if fetch:
        live.fetch_central(data_dir=data_dir, now=now)
    return plans_payload(data_dir=data_dir)


def discover_payload(*, include_native: bool = False, path: Optional[Path | str] = None,
                     catalogue: Optional[Mapping[str, Any]] = None,
                     home: Optional[Path | str] = None,
                     data_dir: Optional[Path | str] = None) -> dict[str, Any]:
    """Find configured accounts and merge them into the store."""
    book, _source = active_catalogue(catalogue or None, data_dir=data_dir)
    started = time.monotonic()
    found = discovery.discover(book, include_native=include_native, home=home)
    merged = store.upsert_discovered(found["accounts"], path)
    # Empty mappings from a completed inventory share real probe outcomes;
    # empty mappings from an unavailable inventory must NOT suppress the
    # saved-family probes accounts_payload runs on its own.
    inventory_ok = (found or {}).get("native_inventory", "ok") == "ok"
    shared_snapshots = (found or {}).get("snapshots") if include_native and inventory_ok else None
    # One shared deadline for the whole request: inventory, discovery
    # probes, store locks and saved-family probes all draw from it, so a
    # slow inventory failure cannot push the request past the transport
    # limit. accounts_payload converts it to a remaining budget at probe
    # time (floored at zero: exhausted budgets report per-family).
    deadline = started + discovery.PROBE_BUDGET_SECONDS
    payload = accounts_payload(native=include_native, path=path, catalogue=book, home=home,
                               native_snapshots=shared_snapshots,
                               native_probes=(found or {}).get("probes")
                               if include_native and inventory_ok else None,
                               probe_missing=not found.get("complete", False),
                               probe_deadline=deadline)
    payload.update({
        "discovered": len(found["accounts"]),
        "added": merged.get("added", []),
        "updated": merged.get("updated", []),
        "slots": found.get("slots") or {},
        "catalogued_without_credential": found.get("catalogued_without_credential") or [],
        "notes": [*found.get("notes", []), *payload.get("notes", [])],
        "native_inventory": found.get("native_inventory", "ok"),
        "complete": found.get("complete", False),
    })
    return payload


#: Fields the account card *derives* at read time. A client that echoes back the
#: object it was given must not fail validation, but it also must not be able to
#: persist a computed value — so these are stripped, and anything else unknown is
#: still rejected.
DERIVED_FIELDS = frozenset({
    "plan", "fee", "quota", "cycle", "effective_arrangement", "plan_proposal", "plan_reconfirmation", "native_state",
    # The probe outcome of the read that produced this card is never a stored
    # field: it describes this request, not the account.
    "native_probe", "rev",
    # Route-eligibility lists are computed from the catalogue per request, so a
    # card posted back unchanged must not try to persist them.
    "plan_choices", "excluded_plans", "seat_revisions", "seat_rev",
    "route_entitlements", "route_entitlement_rev", "route_arrangement",
    "route_relationship_status", "entitlement_owner_id", "entitlement_owner",
})
# `usage_source` and `catalogue_plans` are written by discovery and re-validated
# on the next save, so they are part of the document rather than derived.


def _document(account: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in dict(account).items() if k not in DERIVED_FIELDS}


def save_payload(account_id: str, body: Mapping[str, Any], *, if_rev: Optional[str] = None,
                 path: Optional[Path | str] = None) -> dict[str, Any]:
    """Update an account that this store already knows about.

    ``must_exist`` is deliberate: accounts arrive through discovery, so a PUT for
    an unknown id is either a stale card from another gateway or a mistake. Either
    way it must not create a record here — it raises ``KeyError`` (→ 404).
    """
    payload = {**_document(body), "id": account_id}
    result = store.save_account(payload, path, if_rev=if_rev or (body or {}).get("rev"),
                                must_exist=True)
    return {"ok": True, "account": result["account"], "accounts": result["accounts"]}


def save_arrangement_payload(account_id: str, body: Mapping[str, Any], *,
                             path: Optional[Path | str] = None,
                             catalogue: Optional[Mapping[str, Any]] = None,
                             at: Any = None) -> dict[str, Any]:
    if set(body) != {"arrangement", "owner_account_id", "rev", "route_rev"}:
        raise ValueError("billing arrangement update needs its arrangement and both revision tokens")
    book, _source = active_catalogue(catalogue or None)
    result = store.set_account_arrangement(
        account_id, body.get("arrangement"), owner_account_id=body.get("owner_account_id"),
        if_rev=body.get("rev"), if_route_rev=body.get("route_rev"), path=path,
        catalogue=book, at=at)
    return {"ok": True, "account": result["account"], "accounts": result["accounts"],
            "route_entitlement_rev": result["route_entitlement_rev"]}


def save_seat_payload(account_id: str, body: Mapping[str, Any], *,
                      path: Optional[Path | str] = None) -> dict[str, Any]:
    """Validate a seat update and append it to the profile sidecar."""
    if set(body) != {"revision", "rev", "seat_rev"} or not isinstance(body.get("revision"), dict):
        raise ValueError("seat update needs a revision and both revision tokens")
    revision = body["revision"]
    errors = mem.seat_revision_errors([revision])
    if errors:
        raise ValueError("; ".join(errors))
    if revision.get("quantity") is not None:
        book, _ = active_catalogue()
        plan = mem.plan_index(book).get(revision.get("plan_id"))
        if (not plan or plan.get("billing_arrangement") != "recurring_subscription"
                or not isinstance(plan.get("seat_pricing"), dict)):
            raise ValueError("seat quantity requires a per-seat subscription plan")
    return {"ok": True, **store.append_seat_revision(
        account_id, revision, if_rev=body.get("rev"), if_seat_rev=body.get("seat_rev"), path=path)}


def delete_payload(account_id: str, *, path: Optional[Path | str] = None) -> dict[str, Any]:
    return {"ok": True, **store.delete_account(account_id, path)}


def _load_account(account_id: str, path: Optional[Path | str]) -> dict[str, Any]:
    # strict: a corrupt store must raise, not look like "this account is missing".
    data = store.load_store(path, strict=True)
    account = next((a for a in data.get("accounts", []) if str(a.get("id")) == str(account_id)), None)
    if account is None:
        raise KeyError(account_id)
    return account


def declare_payload(account_id: str, body: Mapping[str, Any], *,
                    path: Optional[Path | str] = None) -> dict[str, Any]:
    """Add a manual exhaustion mark to an account and persist it."""
    account = _load_account(account_id, path)
    entry = mem.declare_exhausted(
        account,
        scope_id=str(body.get("scope_id") or body.get("window") or ""),
        scope_kind=str(body.get("scope_kind") or "window"),
        label=body.get("label"),
        reset_at=body.get("reset_at"),
        note=str(body.get("note") or ""),
    )
    updated = {**account, "manual_exhaustions": [*(account.get("manual_exhaustions") or []), entry]}
    result = store.save_account(updated, path, if_rev=account.get("rev"))
    return {"ok": True, "entry": entry, "account": result["account"]}


def clear_payload(account_id: str, entry_id: str, *, reason: str = "user",
                  path: Optional[Path | str] = None) -> dict[str, Any]:
    account = _load_account(account_id, path)
    entries = account.get("manual_exhaustions") or []
    if not any(str(e.get("id")) == entry_id for e in entries if isinstance(e, dict)):
        raise KeyError(entry_id)
    cleared = [mem.clear_exhaustion(e, reason=reason) if str(e.get("id")) == entry_id else e
               for e in entries if isinstance(e, dict)]
    updated = {**account, "manual_exhaustions": cleared}
    result = store.save_account(updated, path, if_rev=account.get("rev"))
    return {"ok": True, "account": result["account"]}


#: Route-slug suffix → recorded model-family prefixes that wire family covers.
#: Kept explicit and small: a suffixed slug claims usage only when the
#: recorded models belong to that family.
ROUTE_MODEL_FAMILIES: dict[str, tuple[str, ...]] = {
    "anthropic": ("claude",),
    "claude": ("claude",),
}


def _account_kind(account: Mapping[str, Any], book: Any, at: Any) -> Optional[str]:
    """The billing kind one account's arrangement proves, or None.

    Paid membership → its own inference is covered. The resolved arrangement
    decides the rest: an api-only account (including one switched from
    prepaid, which keeps its saved arrangement while api_only is set) is
    charged per call, a prepaid arrangement is prepaid, and a membership whose
    effective fee is a confirmed zero — a free tier such as Nous Free — is
    charged per call at the provider's rates. An unconfirmed arrangement, a
    missing plan or an unpriced plan proves no kind at all: that route stays
    unlabelled rather than being asserted api.
    """
    from . import membership as membership_lib

    if store.paid_membership(account, book, at):
        return "subscription_included"
    # The RESOLVED arrangement decides, not the saved fields: an account
    # switched from prepaid to API-only keeps billing_arrangement="prepaid"
    # while api_only is set, and only the resolved form reflects what bills.
    # Reading the saved field would count that route's spend as credits.
    arrangement = str(account.get("route_arrangement")
                      or membership_lib.billing_arrangement(account) or "").strip().lower()
    if arrangement in {"api_only", "api"}:
        return "api"
    if arrangement == "prepaid":
        return "prepaid"
    if arrangement != "subscription":
        # An unconfirmed arrangement proves no kind at all.
        return None
    plan_id = str(account.get("plan_id") or "").strip()
    custom = membership_lib.custom_plan_view(account)
    plan = (custom if custom and custom.get("id") == plan_id
            else membership_lib.plan_index(book).get(plan_id))
    if not plan:
        return None
    fee = membership_lib.resolve_fee(account, book, at)
    amount = (fee.get("effective") or {}).get("amount")
    if isinstance(amount, (int, float)) and not isinstance(amount, bool) and amount == 0:
        return "api"
    return None


def route_kinds_payload(*, path: Optional[Path | str] = None,
                        catalogue: Optional[Mapping[str, Any]] = None,
                        at: Any = None, current_record: bool | None = None) -> dict[str, str]:
    """Billing kind per route, resolved from the membership arrangements.

    The cost-rule profiles are optional: an installation that bills through
    memberships has no rules file, so every call used to fall to the
    ``unknown`` kind and the credits/extra-cash legs had nothing to attribute.
    This map supplies the same KINDS vocabulary the rules file would:

      * a covered route (a validly-owned included seat, or the account's own
        positively-priced membership) is ``subscription_included``;
      * an api-only account, or a membership whose effective fee is a
        confirmed zero (a free tier), is ``api`` — charged per call at the
        provider's rates;
      * otherwise the resolved arrangement decides: a prepaid arrangement is
        ``prepaid``;
      * an unconfirmed arrangement, a missing plan or an unpriced plan
        carries no kind, so its route stays unlabelled.

    Only routes an account owns unambiguously carry a kind, so an ambiguous
    claim stays unlabelled rather than asserting a billing kind. Failures
    return an empty map: classification never invents a kind from an
    unreadable store.

    ``current_record`` marks whether this classification argues from
    the current saved record; it defaults to ``at is None`` inside the
    resolver. Current reports that captured their own "now" pass
    ``at`` with ``current_record=True`` so the saved ``api_only`` flag
    is applied consistently; an explicit past instant stays historical.
    """
    try:
        book, _catalogue_source = active_catalogue(catalogue or None)
        data = store.load_with_seats(path)
        if data.get("error"):
            return {}
        resolved = store.resolve_route_entitlements(
            data.get("accounts", []), data.get("entitlement_store") or {}, book, at,
            current_record=current_record)
        covered = {str(route).strip().lower()
                   for route, relation in (resolved.get("included_by_route") or {}).items()
                   if relation.get("status") == "valid"}
        claims = resolved.get("claims") or {}
        candidate: dict[str, set[str]] = {}
        for account_id, account in (resolved.get("by_account") or {}).items():
            kind = _account_kind(account, book, at)
            if kind is None:
                continue
            for route in account.get("route_slugs") or []:
                slug = str(route).strip().lower()
                if not slug or claims.get(slug) != [account_id]:
                    continue
                candidate.setdefault(slug, set()).add("subscription_included"
                                                      if slug in covered else kind)
        kinds = {slug: next(iter(values)) for slug, values in candidate.items()
                 if len(values) == 1}
        for slug in covered:
            kinds[slug] = "subscription_included"
    except Exception:
        return {}
    return kinds


def route_matches(slug: Any, provider: Any, model: Any) -> bool:
    """Does a membership route slug govern this recorded provider/model?

    A route slug equals the recorded provider name in the simple case
    (``nous``). Suffixed slugs name a wire family of one provider
    (``commandcode-anthropic``, ``commandcode-claude`` → ``commandcode``) and
    may only claim the usage whose models actually belong to that family —
    never the provider's other routes, or a whole provider's other models
    would be silently exempted from expenditure.
    """
    from .discovery import canonical_provider

    s = canonical_provider(slug)
    p = canonical_provider(provider)
    if not p:
        return False
    if s == p:
        return True
    if not s.startswith(p + "-"):
        return False
    fam = ROUTE_MODEL_FAMILIES.get(s[len(p) + 1:])
    if not fam:
        return False
    m = str(model or "").strip().lower()
    if not m:
        return False
    seg = m.split("/", 1)[0]
    return any(seg == f or m.startswith(f + "/") or m.startswith(f + "-")
               for f in fam)


def route_arrangements_payload(*, path: Optional[Path | str] = None,
                               catalogue: Optional[Mapping[str, Any]] = None,
                               at: Any = None, current_record: bool | None = None) -> dict[str, str]:
    """Membership-resolved routes whose inference is covered by a paid membership.

    Two sources exempt a route from expenditure, and both mean the same thing
    for money: no per-call cash is billed.
      * a validly-owned 'included' route — another account's subscription pays;
      * the account's own membership, when it is a subscription with a positive
        effective price. The fee the member already pays covers the allowance;
        a free or zero-priced membership (Nous Free) is chargeable for all
        inference and its route stays metered.
    Every other arrangement stays an estimate or a recorded charge, and a route
    claimed by more than one account is never exempted on an ambiguous claim.
    Failures return an empty map: an unreadable store never classifies usage.

    ``current_record`` marks whether this resolution argues from the
    current saved record; it defaults to ``at is None`` inside the
    resolver. Current reports that captured their own "now" pass
    ``at`` with ``current_record=True`` so a diverged saved
    ``api_only`` flag revokes dependent coverage here exactly as a
    no-instant lookup does; an explicit past instant stays historical.
    """
    book, _catalogue_source = None, None
    try:
        book, _catalogue_source = active_catalogue(catalogue or None)
        data = store.load_with_seats(path)
        if data.get("error"):
            return {}
        resolved = store.resolve_route_entitlements(
            data.get("accounts", []), data.get("entitlement_store") or {}, book, at,
            current_record=current_record)
        exempt = {str(route).strip().lower(): "included"
                  for route, relation in (resolved.get("included_by_route") or {}).items()
                  if relation.get("status") == "valid"}
        claims = resolved.get("claims") or {}
        for account_id, account in (resolved.get("by_account") or {}).items():
            if not store.paid_membership(account, book, at):
                continue
            for route in account.get("route_slugs") or []:
                slug = str(route).strip().lower()
                if slug and claims.get(slug) == [account_id]:
                    exempt[slug] = "included"
    except Exception:
        return {}
    return exempt

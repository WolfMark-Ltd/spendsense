"""Provider-aware price book for the ledger.

Rates come from the models.dev catalogue Hermes already caches on disk
(``~/.hermes/models_dev_cache.json``), with a bundled snapshot as the offline
fallback. Resolution is deliberately strict:

* an explicit route alias (``xai-oauth`` -> ``xai``, ``openai-codex`` ->
  ``openai``) may map a route to the provider whose list price it serves;
* otherwise the route provider's own catalogue row must contain the model;
* there is **no** cross-provider fallback. An unknown route is unpriced, never
  silently priced with another provider's card.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

M = 1_000_000

# Provenance vocabulary, in resolution precedence. ``models_dev_route`` is the
# PRIMARY basis: an exact provider/model/variant row in Hermes's models.dev
# catalogue. ``official_verified`` means a rate additionally checked against
# the provider's own documentation. ``provider_native`` is a Hermes
# per-credential resolver row, which resolve_rate emits on native hits.
PROVENANCES = ("official_verified", "models_dev_route", "provider_native",
               "third_party", "approximate", "unpriced")

# Hermes billing-route slugs -> models.dev provider ids. Only explicit,
# documented equivalences belong here. A route that is not listed is looked up
# under its own slug and, if absent, stays unpriced.
PROVIDER_ALIASES: dict[str, str] = {
    "anthropic": "anthropic",
    "claude": "anthropic",
    "claude-code": "anthropic",
    "openai": "openai",
    "openai-api": "openai",
    "openai-codex": "openai",
    "codex": "openai",
    "xai": "xai",
    "grok": "xai",
    "xai-oauth": "xai",
    "google": "google",
    "gemini": "google",
    "google-gemini": "google",
    "google-ai-studio": "google",
    "vertex": "google-vertex",
    "vertex-ai": "google-vertex",
    "google-vertex": "google-vertex",
    "bedrock": "amazon-bedrock",
    "amazon-bedrock": "amazon-bedrock",
    "azure": "azure",
    "github-copilot": "github-copilot",
    "copilot": "github-copilot",
    "copilot-acp": "github-copilot",
    "kimi": "moonshotai",
    "moonshot": "moonshotai",
    "moonshot-ai": "moonshotai",
    "moonshotai": "moonshotai",
    "z-ai": "z-ai",
    "zhipu": "z-ai",
    "minimax": "minimax",
    "minimax-cn": "minimax",
    "deepseek": "deepseek",
    "mistral": "mistral",
    "groq": "groq",
    "togetherai": "togetherai",
    "cerebras": "cerebras",
    "fireworks": "fireworks-ai",
    "fireworks-ai": "fireworks-ai",
    "deepinfra": "deepinfra",
    "perplexity": "perplexity",
    "alibaba": "alibaba",
    "openrouter": "openrouter",
    "nous": "nous",
    "meta-ai": "meta",
    "commandcode": "commandcode",
    "opencode": "opencode",
}

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
_BUNDLED = _REPO_ROOT / "catalogue" / "rates.json"
_CATALOGUE_CACHE: dict[tuple[str, float, int], Catalogue] = {}
_CATALOGUE_LOCK = threading.Lock()


@dataclass(frozen=True)
class Tier:
    threshold: int
    input: Optional[float] = None
    output: Optional[float] = None
    cache_read: Optional[float] = None
    cache_write: Optional[float] = None
    #: Named write-retention alternatives, e.g. (("30m", 2.5), ("12h", 5.0)).
    cache_write_rates: tuple[tuple[str, float], ...] = ()
    #: True when the provider bills the tier AT the threshold (``>=``), as xAI
    #: does at 200K; OpenAI bills it only above the threshold (``>``).
    inclusive: bool = False


@dataclass(frozen=True)
class Rate:
    input: Optional[float]
    output: Optional[float]
    cache_read: Optional[float] = None
    cache_write: Optional[float] = None
    tiers: tuple[Tier, ...] = ()
    #: Named write-retention alternatives; ``cache_write`` stays the documented
    #: default (30 minutes for OpenAI) for compatibility with existing readers.
    cache_write_rates: tuple[tuple[str, float], ...] = ()

    def has_base_price(self) -> bool:
        return self.input is not None or self.output is not None


@dataclass(frozen=True)
class Lookup:
    provider: str          # canonical catalogue provider
    route_provider: str    # what Hermes recorded
    model: str
    rate: Rate
    alias_used: bool
    confidence: str        # "aggregator" | "bundled"
    source: str
    provenance: str = "models_dev_route"
    provisional: tuple = ()  # official_verified | models_dev_route | third_party | approximate



@dataclass(frozen=True)
class Priced:
    usd: Optional[float]          # conservative: base rates for every token
    usd_upper: Optional[float]    # upper bound: tier rates where a tier may apply
    tier_possible: bool
    cache_read_defaulted: bool
    cache_write_defaulted: bool
    cache_savings: Optional[float]
    reason: str
    # Defaulted flags for the branch usd_upper actually accumulated: the tier
    # amount when it wins over the base amount, otherwise the base flags.
    upper_cache_read_defaulted: bool = False
    upper_cache_write_defaulted: bool = False


@dataclass(frozen=True)
class Catalogue:
    providers: dict[str, dict[str, Rate]]
    source: str
    confidence: str
    as_of: str
    version: str
    # (provider, model) -> (rate, verified_at) checked against official docs.
    official: dict[tuple[str, str], tuple[Rate, str, tuple]] = field(default_factory=dict)

    def lookup(self, route_provider: str, model: str, *,
               allow_third_party: bool = False,
               allow_approximate: bool = False,
               at: Optional[float] = None) -> Optional[Lookup]:
        """Resolve a rate for the SERVING route, with explicit provenance.

        Order: the route's own catalogue row, then (opt-in) OpenRouter's exact
        row for the same model, then (opt-in) another provider's equivalent.
        A foreign hit is never reported as the route's own price.
        """
        route = (route_provider or "").strip()
        if not model or not route:
            return None
        canonical = PROVIDER_ALIASES.get(route.lower(), route.lower())

        def hit(provider_id: str, provenance: str) -> Optional[Lookup]:
            models = self.providers.get(provider_id)
            if not models:
                return None
            for candidate in (model, model.split("/")[-1]):
                rate = models.get(candidate)
                if rate is not None and rate.has_base_price():
                    return Lookup(
                        provider=provider_id,
                        route_provider=route,
                        model=candidate,
                        rate=rate,
                        alias_used=provider_id != route.lower(),
                        confidence=self.confidence,
                        source=self.source,
                        provenance=provenance,
                    )
            return None

        for candidate in (model, model.split("/")[-1]):
            overlay = self.official.get((canonical, candidate))
            if overlay:
                rate, verified_at, windows = overlay
                rate = _windowed_rate(rate, windows, at)
                provisional = ("cache_read",) if (windows and at is not None
                                                   and _window_active(windows, at)
                                                   and rate.cache_read) else ()
                return Lookup(provider=canonical, route_provider=route, model=candidate,
                              rate=rate, alias_used=canonical != route.lower(),
                              confidence=self.confidence,
                              source=f"{self.source} + official check {verified_at}",
                              provenance="official_verified",
                              **({"provisional": provisional} if 'provisional' in dir() else {}))
        exact = hit(canonical, "models_dev_route")
        if exact:
            return exact
        if allow_third_party and canonical != "openrouter":
            third = hit("openrouter", "third_party")
            if third:
                return third
        if allow_approximate:
            zero_fallback = None
            for provider_id in sorted(self.providers):
                if provider_id in (canonical, "openrouter"):
                    continue
                other = hit(provider_id, "approximate")
                if other is None:
                    continue
                if other.rate.input == 0 and other.rate.output == 0:
                    # A free-tier row must not win over an actual price for
                    # the same model merely by sorting first.
                    zero_fallback = zero_fallback or other
                    continue
                return other
            if zero_fallback is not None:
                return zero_fallback
        return None


    def meta(self) -> dict[str, Any]:
        models = sum(len(v) for v in self.providers.values())
        return {
            "provenance_levels": list(PROVENANCES),
            "official_checks": len(self.official),
            "source": self.source,
            "confidence": self.confidence,
            "as_of": self.as_of,
            "version": self.version,
            "providers": len(self.providers),
            "models": models,
        }


def resolve_rate(
    book: Catalogue,
    route_provider: str,
    model: str,
    *,
    at: Optional[float] = None,
    allow_third_party: bool = False,
    allow_approximate: bool = False,
    native_fetch: bool = True,
) -> tuple[Optional[Lookup], Optional[Any]]:
    """Resolve a rate for the serving route, falling back to provider-native rows.

    Precedence: (1) the catalogue's own chain — official verified overlay >
    route card — without foreign fallbacks; (2) provider-native rows (Hermes'
    per-credential resolver); (3) the requested opt-in third-party/approximate
    borrow. A foreign borrow must never displace an available provider-native
    valuation, so it only applies when both nearer sources miss. The native
    row is returned second so callers can value the *effective* basis
    separately. Returns ``(lookup, native)``; either may be ``None``.
    """
    hit = book.lookup(route_provider, model, at=at)
    if hit is not None:
        return hit, None
    from . import provider_native as _provider_native

    native = _provider_native.lookup(route_provider, model, allow_fetch=native_fetch)
    if native is None:
        if allow_third_party or allow_approximate:
            hit = book.lookup(route_provider, model, allow_third_party=allow_third_party,
                              allow_approximate=allow_approximate, at=at)
        return hit, None
    rate = native.list_rate()
    basis = "list"
    if rate is None:
        # A row without "original" backs the standard list valuation only for
        # sources whose native rows are verifiably standard public prices.
        # Credential-scoped sources (nous, novita, kilocode) discount or scope
        # their rates, so without that block they price the effective basis
        # only and the standard list valuation stays an honest gap.
        if _provider_native.is_public_list_source(route_provider):
            rate = native.effective_rate()
            source = (f"{_provider_native.SOURCE_LABEL} ({native.provider}, "
                      "effective basis, standard public rates)")
            hit = Lookup(
                provider=route_provider,
                route_provider=route_provider,
                model=native.model,
                rate=rate,
                alias_used=False,
                confidence="provider_native",
                source=source,
                provenance="provider_native",
            )
            return hit, native
        return None, native
    source = f"{_provider_native.SOURCE_LABEL} ({native.provider}, {basis} basis)"
    return Lookup(
        provider=route_provider,
        route_provider=route_provider,
        model=native.model,
        rate=rate,
        alias_used=False,
        confidence="provider_native",
        source=source,
        provenance="provider_native",
    ), native


#: Maximum age of a RateMemo before it stops serving cached resolutions and
#: calls through to the live resolvers. Pricing catalogues and provider rows
#: are read-only inputs during a report build, but a pathologically long
#: report (or a mid-report catalogue refresh by another thread) must never
#: serve prices from a previous generation: past this age the memo behaves
#: exactly like no memo. Normal reports finish in seconds; the bound only
#: bites on runs thousands of times slower than the 17k-event baseline.
RATE_MEMO_MAX_AGE_SECONDS = 60.0


class _BypassType:
    __slots__ = ()


_BYPASS = _BypassType()


class RateMemo:
    """Per-report memoisation of pricing resolution.

    One instance per report build; never shared across reports, threads, or
    catalogue generations. Entries are keyed by the EXACT raw inputs (no
    normalisation). Event timestamps are NOT part of the key: the only
    timestamp-sensitive step in the whole resolution chain is the official
    overlay window tariff, and it is applied per event from the cached base
    result using the same ``_windowed_rate``/``_window_active`` functions,
    so windowed routes still price each event at its own time:

    * no branch in ``resolve_rate``/``Catalogue.lookup``/``provider_native``
      conditions on ``at`` — it only flows into the overlay window
      computation — so probing once with ``at=None`` learns the route's
      shape (hit, miss, fallback path, native row) exactly;
    * for official-overlay hits the memo also caches the overlay's window
      table (verified against the probe result itself, never re-derived),
      then applies the tariff per event identically to ``Catalogue.lookup``;
    * ``provider_native.lookup`` takes no timestamp; one entry per
      (provider, model, allow_fetch).
    * catalogue identity is implicit: the memo holds one ``Catalogue`` and
      is discarded with the report, so a reloaded catalogue can never read
      another generation's entries.

    Native ``as_of`` stamps are frozen to the memo's own build time instead
    of wall-clock-per-call. ``as_of`` never flows into analytics, economics,
    billing or ledger figures (it surfaces only on the rates endpoint,
    which does not use a memo); freezing removes per-call nondeterminism
    so identical reports compare byte-identical.

    Expired memos (older than ``RATE_MEMO_MAX_AGE_SECONDS``) bypass the
    cache and call through, preserving exact legacy behaviour. If an
    overlay entry ever has an unexpected shape, that route is marked
    unmemoiseable and also calls through per event.
    """

    def __init__(self, book: Catalogue, *, as_of: Optional[str] = None,
                 max_age_s: float = RATE_MEMO_MAX_AGE_SECONDS) -> None:
        import time as _time

        self._book = book
        self._as_of = as_of if as_of is not None else _time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", _time.gmtime())
        self._max_age_s = max_age_s
        self._born = _time.monotonic()
        self._resolve_cache: dict[tuple, tuple] = {}
        self._native_cache: dict[tuple, Any] = {}
        self._coverage_cache: dict[str, bool] = {}
        self._lookup_cache: dict[tuple, Any] = {}

    @property
    def catalogue(self) -> Catalogue:
        return self._book

    @property
    def as_of(self) -> str:
        return self._as_of

    def _expired(self) -> bool:
        import time as _time

        return (_time.monotonic() - self._born) >= self._max_age_s

    def _freeze_native(self, native: Any) -> Any:
        if native is None:
            return None
        if not getattr(native, "as_of", None) or native.as_of == self._as_of:
            # An honestly unknown stamp stays unknown: freezing it to the
            # memo time would fabricate a freshness the evidence never had.
            return native
        import dataclasses as _dc

        try:
            return _dc.replace(native, as_of=self._as_of)
        except Exception:
            return native

    def _shape(self, provider: str, model: str, *, allow_third_party: bool,
               allow_approximate: bool, native_fetch: bool,
               ) -> tuple[Any, Any, Any]:
        """Learn a route's resolution shape with one ``at=None`` probe.

        Returns ``(lookup, native, windows)`` where ``windows`` is the
        official-overlay window table when the probe hit a windowed overlay,
        else ``()``. No branch in the resolution chain conditions on ``at``
        (verified against ``Catalogue.lookup``/``resolve_rate``), so the
        probe result holds for every event time; only the window tariff
        itself is applied per event. Unverifiable overlay shapes return the
        ``_BYPASS`` marker instead of memoising.
        """
        key = (provider, model, bool(allow_third_party),
               bool(allow_approximate), bool(native_fetch))
        entry = self._resolve_cache.get(key)
        if entry is not None:
            return entry
        lookup, native = resolve_rate(self._book, provider, model, at=None,
                                      allow_third_party=allow_third_party,
                                      allow_approximate=allow_approximate,
                                      native_fetch=native_fetch)
        windows: Any = ()
        if lookup is not None and lookup.provenance == "official_verified":
            overlay = self._book.official.get((lookup.provider, lookup.model))
            if (overlay is None or len(overlay) < 3
                    or overlay[0] != lookup.rate):
                entry = _BYPASS
                self._resolve_cache[key] = entry
                return entry
            windows = overlay[2] or ()
        entry = (lookup, self._freeze_native(native), windows)
        self._resolve_cache[key] = entry
        return entry

    @staticmethod
    def _apply_windows(lookup: Optional[Lookup], windows: Any, at: Any) -> Optional[Lookup]:
        """Apply the overlay window tariff for one event's own time.

        Mirrors ``Catalogue.lookup`` lines for official hits exactly: same
        ``_windowed_rate``/``_window_active`` functions and arguments, so a
        windowed route prices each event at its own timestamp. Unparsable
        ``at`` raises from ``_window_active`` exactly as the unmemoised
        path does.
        """
        if lookup is None or not windows:
            return lookup
        import dataclasses as _dc

        rate = _windowed_rate(lookup.rate, windows, at)
        provisional = ("cache_read",) if (windows and at is not None
                                          and _window_active(windows, at)
                                          and rate.cache_read) else ()
        return _dc.replace(lookup, rate=rate, provisional=provisional)

    def resolve(self, route_provider: str, model: str, *,
                at: Any = None,
                allow_third_party: bool = False,
                allow_approximate: bool = False,
                native_fetch: bool = True,
                ) -> tuple[Optional[Lookup], Optional[Any]]:
        if self._expired():
            return resolve_rate(self._book, route_provider, model, at=at,
                                allow_third_party=allow_third_party,
                                allow_approximate=allow_approximate,
                                native_fetch=native_fetch)
        entry = self._shape(route_provider, model,
                            allow_third_party=allow_third_party,
                            allow_approximate=allow_approximate,
                            native_fetch=native_fetch)
        if entry is _BYPASS:
            return resolve_rate(self._book, route_provider, model, at=at,
                                allow_third_party=allow_third_party,
                                allow_approximate=allow_approximate,
                                native_fetch=native_fetch)
        lookup, native, windows = entry
        return self._apply_windows(lookup, windows, at), native

    def lookup(self, provider: str, model: str, *,
               at: Any = None) -> Optional[Lookup]:
        """Memoised ``Catalogue.lookup`` with default flags.

        Unlike :meth:`resolve`, this never touches provider-native rows —
        it mirrors ``book.lookup(provider, model, at=at)`` exactly, for
        call sites that price from the catalogue card alone.
        """
        if self._expired():
            return self._book.lookup(provider, model, at=at)
        key = (provider, model)
        entry = self._lookup_cache.get(key)
        if entry is None:
            probe = self._book.lookup(provider, model, at=None)
            windows: Any = ()
            if probe is not None and probe.provenance == "official_verified":
                overlay = self._book.official.get((probe.provider, probe.model))
                if (overlay is None or len(overlay) < 3
                        or overlay[0] != probe.rate):
                    self._lookup_cache[key] = _BYPASS
                    return self._book.lookup(provider, model, at=at)
                windows = overlay[2] or ()
            entry = (probe, windows)
            self._lookup_cache[key] = entry
        if entry is _BYPASS:
            return self._book.lookup(provider, model, at=at)
        probe, windows = entry
        return self._apply_windows(probe, windows, at)

    def native(self, provider: str, model: str, *,
               allow_fetch: bool = True) -> Optional[Any]:
        """Memoised ``provider_native.lookup`` for this report's catalogue."""
        if self._expired():
            from . import provider_native as _provider_native

            return _provider_native.lookup(provider, model, allow_fetch=allow_fetch)
        key = (provider, model, bool(allow_fetch))
        if key not in self._native_cache:
            from . import provider_native as _provider_native

            self._native_cache[key] = self._freeze_native(
                _provider_native.lookup(provider, model, allow_fetch=allow_fetch))
        return self._native_cache[key]

    def covers_provider(self, provider: str) -> bool:
        """Memoise native coverage only for this report's bounded lifetime."""
        from . import provider_native

        if self._expired():
            return provider_native.covers_provider(provider)
        if provider not in self._coverage_cache:
            self._coverage_cache[provider] = provider_native.covers_provider(provider)
        return self._coverage_cache[provider]


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _retention_minutes(name: str) -> int:
    """Sort key for retention labels such as ``30m`` or ``12h`` (unknown last)."""
    match = re.fullmatch(r"\s*(\d+)\s*([mh])\s*", name or "")
    if not match:
        return 10**9
    return int(match.group(1)) * (60 if match.group(2) == "h" else 1)


def _write_rates(value: Any) -> tuple[tuple[str, float], ...]:
    """Parse named write-retention prices, de-duplicated and ordered by duration.

    Accepts ``[{"retention": "30m", "rate": 2.5}, …]``. A malformed or empty
    entry is dropped rather than guessed.
    """
    if not isinstance(value, list):
        return ()
    out: dict[str, float] = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        name = str(item.get("retention") or "").strip()
        rate = _num(item.get("rate"))
        if name and rate is not None:
            out[name] = rate
    return tuple(sorted(out.items(), key=lambda pair: (_retention_minutes(pair[0]), pair[0])))


def _flag(value: Any) -> bool:
    """True for a JSON ``true``/1/"true"; everything else is False."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in ("1", "true", "yes")


def _tier_from_dict(raw: dict[str, Any]) -> Optional[Tier]:
    if not isinstance(raw, dict):
        return None
    tier = raw.get("tier") if isinstance(raw.get("tier"), dict) else {}
    threshold = _num(tier.get("size") if tier else raw.get("threshold"))
    if not threshold:
        return None
    return Tier(
        threshold=int(threshold),
        input=_num(raw.get("input")),
        output=_num(raw.get("output")),
        cache_read=_num(raw.get("cache_read")),
        cache_write=_num(raw.get("cache_write")),
        cache_write_rates=_write_rates(raw.get("cache_write_rates")),
        inclusive=_flag(raw.get("inclusive")),
    )


def _rate_from_cost(cost: Any) -> Optional[Rate]:
    """Normalise a models.dev ``cost`` block into a Rate.

    Both input and output must be present. A partially specified row is not a
    usable price: pricing an output-only model at zero input would understate
    every prompt. Rows with ``{}`` (images, videos, embeddings without text
    pricing) are ignored.
    """
    if not isinstance(cost, dict):
        return None
    inp = _num(cost.get("input"))
    out = _num(cost.get("output"))
    if inp is None or out is None:
        return None

    tiers: list[Tier] = []
    for raw in cost.get("tiers") or []:
        tier = _tier_from_dict(raw)
        if tier:
            tiers.append(tier)

    over = cost.get("context_over_200k")
    if not tiers and isinstance(over, dict):
        tiers.append(
            Tier(
                threshold=200_000,
                input=_num(over.get("input")),
                output=_num(over.get("output")),
                cache_read=_num(over.get("cache_read")),
                cache_write=_num(over.get("cache_write")),
            )
        )

    tiers.sort(key=lambda t: t.threshold)
    return Rate(
        input=inp,
        output=out,
        cache_read=_num(cost.get("cache_read")),
        cache_write=_num(cost.get("cache_write")),
        tiers=tuple(tiers),
        cache_write_rates=_write_rates(cost.get("cache_write_rates")),
    )


def _window_bound(value: Any, *, until: bool) -> float:
    """ISO date or datetime to a Unix timestamp for a window bound.

    A date-only ``until`` runs through that whole day (exclusive bound at the
    next midnight); a date-only ``from`` starts at its midnight UTC.
    """
    text = str(value).strip()
    moment = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    bound_ts = moment.timestamp()
    if until and "T" not in text and " " not in text:
        bound_ts += 86400
    return bound_ts


def _window_in_bounds(window: tuple, ts: float) -> bool:
    if len(window) <= 7:
        return True
    lo, hi = window[7]
    return (lo is None or ts >= lo) and (hi is None or ts < hi)


def _window_active(windows: tuple, at: Optional[float]) -> bool:
    if at is None:
        return False
    ts = float(at)
    moment = datetime.fromtimestamp(ts, timezone.utc)
    minute = moment.hour * 60 + moment.minute
    for window in windows:
        days, start, end = window[0], window[1], window[2]
        if days and moment.weekday() not in days:
            continue
        if not _window_in_bounds(window, ts):
            continue
        inside = start <= minute < end if start <= end else (minute >= start or minute < end)
        if inside:
            return True
    return False


def _windowed_rate(rate: Rate, windows: tuple, at: Optional[float]) -> Rate:
    """Apply a provider's published peak/off-peak window for the call's own time.

    Windows are (start_minute, end_minute, input, output, cache_read, cache_write)
    in the overlay's declared UTC offset. With no timestamp, or no matching window,
    the base rate stands — never a guessed tariff.
    """
    if not windows or at is None:
        return rate
    try:
        moment = datetime.fromtimestamp(float(at), timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return rate
    minute = moment.hour * 60 + moment.minute
    weekday = moment.weekday()  # Monday = 0, matching published Mon-Fri windows
    for window in windows:
        days, start, end, inp, out, cr, cw, *_rest = window
        if days and weekday not in days:
            continue
        if not _window_in_bounds(window, float(at)):
            continue
        inside = start <= minute < end if start <= end else (minute >= start or minute < end)
        if not inside:
            continue
        return Rate(
            input=inp if inp is not None else rate.input,
            output=out if out is not None else rate.output,
            cache_read=cr if cr is not None else rate.cache_read,
            cache_write=cw if cw is not None else rate.cache_write,
            tiers=rate.tiers,
            cache_write_rates=rate.cache_write_rates,
        )
    return rate


def load_official(path: Optional[Path] = None) -> dict[tuple[str, str], tuple[Rate, str, tuple]]:
    """Selectively verified rates, checked against a provider's own documentation.

    Empty by default. This is an editorial overlay for important rates, gaps and
    conditions the catalogue cannot express — not a second data pipeline.
    """
    target = Path(path) if path else _REPO_ROOT / "catalogue" / "official-verified.json"
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    if not isinstance(raw, dict) or not isinstance(raw.get("verified"), list):
        return out
    rate_keys = ("input", "output", "cache_read", "cache_write")
    for row in raw["verified"]:
        if not isinstance(row, dict):
            continue
        provider = str(row.get("provider") or "").lower().strip()
        model = str(row.get("model") or "").strip()
        if not provider or not model:
            continue
        base = {key: _num(row.get(key)) for key in rate_keys}
        if base["input"] is None or base["output"] is None or any(
            row.get(key) is not None and base[key] is None for key in rate_keys
        ):
            continue
        raw_tiers = row.get("tiers") or []
        raw_windows = row.get("windows") or []
        if not isinstance(raw_tiers, list) or not isinstance(raw_windows, list):
            continue
        tiers = [t for t in (_tier_from_dict(raw_tier) for raw_tier in raw_tiers) if t]
        tiers.sort(key=lambda t: t.threshold)
        rate = Rate(**base, tiers=tuple(tiers),
                    cache_write_rates=_write_rates(row.get("cache_write_rates")))
        windows = []
        for window in raw_windows:
            try:
                start = int(window["start_minute"])
                end = int(window["end_minute"])
                days = window.get("days")
                days = frozenset(int(d) for d in days) if isinstance(days, list) and days else None
            except (KeyError, TypeError, ValueError, OverflowError):
                break
            values = tuple(_num(window.get(key)) for key in rate_keys)
            if any(window.get(key) is not None and value is None
                   for key, value in zip(rate_keys, values)):
                break
            try:
                bounds = (_window_bound(window["from"], until=False)
                          if window.get("from") is not None else None,
                          _window_bound(window["until"], until=True)
                          if window.get("until") is not None else None)
            except (TypeError, ValueError, OverflowError):
                break
            windows.append((days, start, end, *values, bounds))
        else:
            out[(provider, model)] = (rate, str(row.get("verified_at") or ""), tuple(windows))
    return out


def _parse_catalogue(raw: Any, *, source: str, confidence: str, as_of: str, version: str,
                     official: Optional[dict] = None) -> Optional[Catalogue]:
    if not isinstance(raw, dict):
        return None
    providers_raw = raw.get("providers")
    if not isinstance(providers_raw, dict):
        # models.dev cache shape: {"data": {provider: {"models": {...}}}}
        data = raw.get("data", raw)
        if not isinstance(data, dict):
            return None
        providers_raw = data

    providers: dict[str, dict[str, Rate]] = {}
    for provider, entry in providers_raw.items():
        if not isinstance(provider, str) or not isinstance(entry, dict):
            continue
        models_raw = entry.get("models")
        if not isinstance(models_raw, dict):
            # bundled shape: provider -> {model: {cost...}} or {model: rate...}
            models_raw = entry
        models: dict[str, Rate] = {}
        for model, model_entry in models_raw.items():
            if not isinstance(model, str) or not isinstance(model_entry, dict):
                continue
            cost = model_entry.get("cost")
            if cost is None and any(k in model_entry for k in ("input", "output")):
                cost = model_entry
            rate = _rate_from_cost(cost)
            if rate is not None:
                models[model] = rate
        if models:
            providers[provider] = models

    if not providers:
        return None
    return Catalogue(
        providers=providers,
        source=source,
        confidence=confidence,
        as_of=as_of,
        version=version,
        official=official or {},
    )


def _iso_mtime(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    except OSError:
        return ""


def _load_json(path: Path) -> Any:
    with path.open(encoding="utf-8-sig") as handle:
        return json.load(handle)


def _default_cache_path() -> Path:
    """Active Hermes home's models.dev cache (profile-aware when available)."""
    try:
        from hermes_constants import get_hermes_home  # type: ignore

        return Path(get_hermes_home()) / "models_dev_cache.json"
    except Exception:
        return Path.home() / ".hermes" / "models_dev_cache.json"


def load_catalogue(models_dev_cache: Optional[Path] = None) -> Catalogue:
    """Load the freshest available price book.

    Order: Hermes' models.dev cache (authoritative, refreshed by Hermes), then
    the bundled snapshot. The cache is 5-6 MB and read once per request; the
    report is small, so this stays comfortably sub-second.
    """
    cache_path = Path(
        models_dev_cache
        or os.environ.get("HERMES_MODELS_DEV_CACHE")
        or _default_cache_path()
    )
    if cache_path.exists():
        try:
            stat = cache_path.stat()
        except OSError:
            stat = None
        key = (str(cache_path), stat.st_mtime, stat.st_size) if stat else None
        if key:
            with _CATALOGUE_LOCK:
                cached = _CATALOGUE_CACHE.get(key)
            if cached is not None:
                return cached
        official = load_official()
        try:
            catalogue = _parse_catalogue(
                _load_json(cache_path),
                source=f"models.dev cache ({cache_path.name})",
                confidence="aggregator",
                as_of=_iso_mtime(cache_path),
                version="models.dev",
                official=official,
            )
            if catalogue:
                if key:
                    with _CATALOGUE_LOCK:
                        _CATALOGUE_CACHE.clear()
                        _CATALOGUE_CACHE[key] = catalogue
                return catalogue
        except (OSError, ValueError):
            pass

    if _BUNDLED.exists():
        try:
            bundled = _load_json(_BUNDLED)
            catalogue = _parse_catalogue(
                bundled,
                source="bundled models.dev snapshot",
                confidence="bundled",
                as_of=str(bundled.get("generated_at") or ""),
                version=str(bundled.get("version") or "bundled"),
                official=load_official(),
            )
            if catalogue:
                return catalogue
        except (OSError, ValueError):
            pass

    return Catalogue(providers={}, source="none", confidence="none", as_of="", version="none",
                     official=load_official())


def _band_rate(rate: Rate, tier: Tier) -> Rate:
    """The rate row that applies inside ``tier``, inheriting unset fields."""
    # A tier that names retention prices without its own scalar takes the
    # cheapest (shortest-retention) option as its scalar, so the compatibility
    # number is always one of the prices the tier actually publishes. A tier
    # that overrides the scalar without alternatives cannot inherit the base
    # card's options: its write price is a different one.
    if tier.cache_write_rates:
        tier_scalar = (tier.cache_write if tier.cache_write is not None
                       else tier.cache_write_rates[0][1])
        write_options = tier.cache_write_rates
    elif tier.cache_write is None:
        tier_scalar, write_options = None, rate.cache_write_rates
    else:
        tier_scalar, write_options = tier.cache_write, ()
    return Rate(
        input=tier.input if tier.input is not None else rate.input,
        output=tier.output if tier.output is not None else rate.output,
        cache_read=tier.cache_read if tier.cache_read is not None else rate.cache_read,
        cache_write=tier_scalar if tier_scalar is not None else rate.cache_write,
        tiers=(),
        cache_write_rates=write_options,
    )


def _effective_rate(rate: Rate, avg_prompt: float) -> tuple[Rate, bool]:
    """Apply whole-request context tiers (models.dev semantics).

    Per-call prompt sizes are not stored, so the caller passes the average
    prompt size of the row. This is a heuristic; the report labels it.
    """
    if not rate.tiers or avg_prompt <= 0:
        return rate, False
    applicable = [t for t in rate.tiers
                  if (avg_prompt >= t.threshold if t.inclusive else avg_prompt > t.threshold)]
    if not applicable:
        return rate, False
    tier = max(applicable, key=lambda t: t.threshold)
    return _band_rate(rate, tier), True


def reachable_band_lowers_cost(
    rate: Rate, prompt_tokens: float, *,
    input_tokens: int, output_tokens: int,
    cache_read_tokens: int, cache_write_tokens: int,
    current_usd: float | None,
) -> bool:
    """True when an unentered band would price the recorded tokens below ``current_usd``.

    An unproven counter can add prompt tokens and move the request into a band
    that reprices every token. If that band is cheaper for the recorded usage,
    the amount at the recorded band is not a lower bound on the true cost.
    """
    if current_usd is None:
        return False
    for tier in rate.tiers:
        reachable = (tier.threshold > prompt_tokens if tier.inclusive
                     else tier.threshold >= prompt_tokens)
        if not reachable:
            continue
        band = _band_rate(rate, tier)
        amount, _ = _amount(band, input_tokens, output_tokens,
                            cache_read_tokens, cache_write_tokens)
        if amount < current_usd - 1e-12:
            return True
    return False


def reaches_unapplied_tier(rate: Rate, prompt_tokens: float) -> bool:
    """True when more tokens in the same request could enter a new band.

    A tier applies above its threshold when exclusive, or at it when
    inclusive. It is therefore still reachable when the recorded prompt is at
    or below an exclusive threshold, or strictly below an inclusive one. A
    threshold already crossed is the applicable band and is not reachable.

    Pass the catalogue rate, not an ``_effective_rate`` result: the latter has
    its ``tiers`` stripped once a band is selected.
    """
    return any(
        tier.threshold > prompt_tokens if tier.inclusive
        else tier.threshold >= prompt_tokens
        for tier in rate.tiers
    )


def _amount(rate: Rate, input_tokens: int, output_tokens: int,
            cache_read_tokens: int, cache_write_tokens: int) -> tuple[float, float]:
    """Return (USD, cache savings) at one rate row."""
    in_rate = rate.input if rate.input is not None else 0.0
    out_rate = rate.output if rate.output is not None else 0.0
    cache_read_rate = rate.cache_read if rate.cache_read is not None else in_rate
    cache_write_rate = rate.cache_write if rate.cache_write is not None else in_rate
    usd = (
        input_tokens * in_rate
        + cache_read_tokens * cache_read_rate
        + cache_write_tokens * cache_write_rate
        + output_tokens * out_rate
    ) / M
    savings = cache_read_tokens * max(0.0, in_rate - cache_read_rate) / M
    return usd, savings


def known_amount(rate: Rate, fresh: int, output: int, read: int, write: int
                 ) -> tuple[Optional[float], Optional[str]]:
    """Estimate missing cache components at input, retaining the evidence gap."""
    missing_base = (fresh > 0 and rate.input is None) or (output > 0 and rate.output is None)
    if rate.input is None:
        fresh = 0
    if rate.output is None:
        output = 0
    missing_read = read > 0 and rate.cache_read is None
    missing_write = write > 0 and rate.cache_write is None
    reason = ("no_base_rate" if missing_base else
              "cache_rates_missing" if missing_read and missing_write else
              "write_rate_missing" if missing_write else
              "read_rate_missing" if missing_read else None)
    if missing_read and rate.input is None:
        read = 0
    if missing_write and rate.input is None:
        write = 0
    if reason and not (fresh or output or read or write):
        return None, reason
    return _amount(rate, fresh, output, read, write)[0], reason


def price(
    rate: Rate,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    calls: int = 0,
) -> Priced:
    """Price one usage row, returning a base and an upper bound.

    Context tiers apply per request in the vendor's price book, but Hermes
    stores one aggregate per session/model. With only the average prompt size
    we cannot know how many calls crossed the threshold. Rather than guess:

    * ``usd`` uses base rates for every token (a conservative lower bound);
    * ``usd_upper`` uses the tier for every token when the average suggests the
      threshold was crossed (an upper bound);
    * ``tier_possible`` tells the caller the two differ, so the UI can show
      "from $X (up to $Y)" instead of a false point estimate.
    """
    input_tokens = max(0, int(input_tokens or 0))
    output_tokens = max(0, int(output_tokens or 0))
    cache_read_tokens = max(0, int(cache_read_tokens or 0))
    cache_write_tokens = max(0, int(cache_write_tokens or 0))
    prompt_tokens = input_tokens + cache_read_tokens + cache_write_tokens
    # No call count means no defensible per-call average; stay at base rates.
    avg_prompt = prompt_tokens / calls if calls and calls > 0 else 0.0

    if rate.input is None or rate.output is None:
        return Priced(None, None, False, False, False, None, "no_base_rate")

    tiered, tier_possible = _effective_rate(rate, avg_prompt)
    base_usd, savings = _amount(rate, input_tokens, output_tokens,
                                cache_read_tokens, cache_write_tokens)
    upper_usd = (_amount(tiered, input_tokens, output_tokens,
                         cache_read_tokens, cache_write_tokens)[0]
                 if tier_possible else base_usd)

    cache_read_defaulted = cache_read_tokens > 0 and rate.cache_read is None
    cache_write_defaulted = cache_write_tokens > 0 and rate.cache_write is None
    if tier_possible and upper_usd > base_usd:
        upper_cache_read_defaulted = cache_read_tokens > 0 and tiered.cache_read is None
        upper_cache_write_defaulted = cache_write_tokens > 0 and tiered.cache_write is None
    else:
        upper_cache_read_defaulted = cache_read_defaulted
        upper_cache_write_defaulted = cache_write_defaulted

    return Priced(
        usd=round(base_usd, 6),
        usd_upper=round(max(base_usd, upper_usd), 6),
        tier_possible=tier_possible and upper_usd > base_usd,
        cache_read_defaulted=cache_read_defaulted,
        cache_write_defaulted=cache_write_defaulted,
        cache_savings=round(savings, 6),
        reason="ok",
        upper_cache_read_defaulted=upper_cache_read_defaulted,
        upper_cache_write_defaulted=upper_cache_write_defaulted,
    )

"""Provider-native pricing: effective and list rates read from the provider.

Some serving routes have no models.dev catalogue card at all (Nous is the live
example), and even priced cards can miss the exact dated variant a route
records. Hermes already resolves per-credential pricing for exactly those
providers (``hermes_cli.models_pricing.get_native_model_pricing``), returning
the provider's own per-model price rows from its native API.

A provider price row carries two different bases, and both are the provider's
own statement:

* the row's ``prompt`` / ``completion`` / ``input_cache_read`` rates are what
  the provider bills on this credential — the *effective* rates. For Nous
  these are the discounted credits rates, verified to the tenth decimal
  against a provider usage export on 2026-11-25;
* the optional ``original`` block is the provider's undiscounted *list*
  pricing (verified equal to the portal's published list for Nous).

Neither figure is invented here and no discount is hardcoded: the
effective/list split comes verbatim from the provider's row. SpendSense
precedence is unchanged above this source: official verified overlay > route
catalogue card (Hermes models.dev cache, then bundled) > provider-native rows
> opt-in third-party/approximate. Provider-native rows only fill gaps.

Import and network behaviour: ``hermes_cli`` is imported lazily and guarded —
when it is unavailable (CI, bare probes, plugin probes without the host app)
the resolver reports unavailable and pricing falls through exactly as before.
Reads are ``cached_only`` (never provider I/O) whenever a cache entry exists;
when none does, one bounded fetch runs per TTL window against the free
provider metadata endpoint — no inference usage, no credential logging.
"""
from __future__ import annotations

import math
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from .discovery import hermes_home
from .pricing import Rate

# One refresh attempt per provider per window. Hermes' own per-credential
# catalog cache enforces its TTL underneath this; the marker here only stops a
# cold cache from re-dialing on every row of a large report.
NATIVE_TTL_SECONDS = 300.0
SOURCE_LABEL = "provider-native rates"

_lock = threading.Lock()
_import_failed = False          # hermes_cli unavailable in this process
_last_fetch_attempt: dict[tuple[Path, str], float] = {}
_in_flight: dict[tuple[Path, str], Future] = {}
_missing_provider: set[tuple[Path, str]] = set()


@dataclass(frozen=True)
class NativeRate:
    """One provider-native price row, per-token strings scaled to $/MTok."""

    provider: str
    model: str
    input: float                        # effective (billed) input, $/MTok
    output: float                       # effective (billed) output, $/MTok
    cache_read: Optional[float]         # effective cache-read, $/MTok
    cache_write: Optional[float] = None  # effective cache-write, $/MTok
    list_input: Optional[float] = None  # provider-published list ("original")
    list_output: Optional[float] = None
    list_cache_read: Optional[float] = None
    list_cache_write: Optional[float] = None
    as_of: str = ""

    def list_rate(self) -> Optional[Rate]:
        """The row's list basis, when the provider publishes one."""
        if self.list_input is None or self.list_output is None:
            return None
        return Rate(input=self.list_input, output=self.list_output,
                    cache_read=self.list_cache_read,
                    cache_write=self.list_cache_write)

    def effective_rate(self) -> Rate:
        """The row's effective (billed) basis."""
        return Rate(input=self.input, output=self.output,
                    cache_read=self.cache_read, cache_write=self.cache_write)


def unavailable() -> bool:
    """True when the Hermes resolver cannot be used in this process."""
    return _import_failed


def is_public_list_source(provider: str) -> bool:
    """Whether this provider's native rows are verifiably standard public API
    prices (no credential-specific discounting) — see NATIVE_PUBLIC_LIST_SOURCES."""
    return provider.strip().lower() in NATIVE_PUBLIC_LIST_SOURCES


def reset_for_tests() -> None:
    """Clear module state and restore the real resolver (test isolation only)."""
    global _import_failed, _resolver
    with _lock:
        _import_failed = False
        _last_fetch_attempt.clear()
        _in_flight.clear()
        _missing_provider.clear()
        if _real_resolver is not None:
            _resolver = _real_resolver


def _resolver() -> Optional[Callable[..., dict[str, dict[str, Any]]]]:
    """The Hermes pricing resolver, or None when the host app is absent."""
    global _import_failed
    try:
        from hermes_cli.models_pricing import get_native_model_pricing
        return get_native_model_pricing
    except Exception:
        with _lock:
            _import_failed = True
        return None


# The untouched module function, so reset_for_tests can undo test patches.
_real_resolver: Optional[Callable[..., dict[str, dict[str, Any]]]] = None
_real_resolver = _resolver


def _has_native_fetcher(provider: str) -> Optional[bool]:
    """True/False when Hermes' resolver definitively serves (or lacks) this
    provider; ``None`` when the verdict is unknown (the internals could not be
    imported or normalisation raised). An unknown status is never treated as
    permanent absence — the caller retries it later instead.

    Distinguishes "the provider publishes no native pricing" (permanent) from
    "the fetch failed or returned nothing this time" (retryable): Hermes
    returns ``{}`` for both, but only exposes a fetcher for supported
    providers.
    """
    try:
        from hermes_cli.models_pricing import supports_native_pricing

        return supports_native_pricing(provider)
    except Exception:
        return None


def _per_mtok(value: Any) -> Optional[float]:
    """A provider per-token price string/number as $/MTok; None when absent.

    Non-finite and negative values are invalid metadata, not prices: they are
    rejected so they can never reach a valuation or a serialised payload. An
    explicit zero is a real rate (free tiers) and stays valid.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        rate = float(value) * 1_000_000.0
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(rate) or rate < 0:
        return None
    return rate


def _native_rates(provider: str, *, allow_fetch: bool) -> dict[str, dict[str, Any]]:
    """The provider's native price rows, or ``{}`` when unavailable.

    A provider Hermes' resolver does not serve at all is marked permanently
    unsupported. A served provider whose fetch raised or returned nothing is
    *not*: the result stays empty this window and the next TTL window retries,
    so a transient failure or a credential becoming available later cannot
    disable native pricing for the process lifetime.
    """
    key = provider.strip().lower()
    if not key:
        return {}
    profile_key = (hermes_home(), key)
    if profile_key in _missing_provider:
        return {}
    # The fetcher verdict uses the real resolver only: a test-injected (or
    # otherwise patched) resolver is authoritative for this process. A
    # definitive "no native fetcher" is permanent absence; anything unknown
    # (the internals could not be imported, normalisation raised) is left
    # retryable rather than cached as absence.
    if _resolver is _real_resolver:
        supported = _has_native_fetcher(key)
        if supported is False:
            # One permanent verdict per provider and profile:
            # Hermes serves no native source for it, so no future
            # call can price this route.
            with _lock:
                _missing_provider.add(profile_key)
            return {}
        if supported is None:
            # Unknown support status: stay retryable, nothing priced now.
            return {}
    resolver = _resolver()
    if resolver is None:
        return {}
    with _lock:
        pending = _in_flight.get(profile_key)
        last = _last_fetch_attempt.get(profile_key)
        fresh = last is not None and (time.monotonic() - last) < NATIVE_TTL_SECONDS
        need_fetch = pending is None and allow_fetch and not fresh
        if need_fetch:
            pending = _in_flight[profile_key] = Future()

    # A report memoises misses too. Share the active refresh instead of
    # consulting a still-empty host cache. Neither waits nor I/O hold _lock.
    if pending is not None and not need_fetch:
        return pending.result()

    rows = {}
    try:
        rows = resolver(key, cached_only=not need_fetch) or {}
    except Exception:
        # Transient: retry after the TTL window.
        pass
    finally:
        if need_fetch:
            pending.set_result(rows)
            with _lock:
                _last_fetch_attempt[profile_key] = time.monotonic()
                del _in_flight[profile_key]
    return rows


def _row_rate(provider: str, model: str, row: dict[str, Any], as_of: str) -> Optional[NativeRate]:
    """Parse one provider row; ``None`` when it cannot price honestly.

    Both base prices must be present and valid (an explicitly supplied zero is
    a real free-tier rate; a missing side is not). An ``input_cache_read`` that
    is present but invalid rejects the whole row: one piece of broken metadata
    must not turn into an invented zero.
    """
    if not isinstance(row, dict):
        return None
    eff_in = _per_mtok(row.get("prompt"))
    eff_out = _per_mtok(row.get("completion"))
    if eff_in is None or eff_out is None:
        return None
    raw_read = row.get("input_cache_read")
    cache_read = _per_mtok(raw_read)
    if raw_read is not None and cache_read is None:
        return None
    # Same naming convention as input_cache_read. A present-but-invalid
    # write rate rejects the row for the same reason as a bad read rate.
    raw_write = row.get("input_cache_write")
    cache_write = _per_mtok(raw_write)
    if raw_write is not None and cache_write is None:
        return None
    raw_original = row.get("original")
    original: dict[str, Any] = raw_original if isinstance(raw_original, dict) else {}
    list_in = _per_mtok(original.get("prompt"))
    list_out = _per_mtok(original.get("completion"))
    raw_list_read = original.get("input_cache_read")
    list_read = _per_mtok(raw_list_read)
    raw_list_write = original.get("input_cache_write")
    list_write = _per_mtok(raw_list_write)
    # Reject a malformed list basis as a unit while retaining independently
    # valid effective rates. Omitted cache metadata remains unknown.
    if (list_in is None or list_out is None
            or (raw_list_read is not None and list_read is None)
            or (raw_list_write is not None and list_write is None)):
        list_in = list_out = list_read = list_write = None
    return NativeRate(
        provider=provider,
        model=model,
        input=eff_in,
        output=eff_out,
        cache_read=cache_read,
        cache_write=cache_write,
        list_input=list_in,
        list_output=list_out,
        list_cache_read=list_read,
        list_cache_write=list_write,
        as_of=as_of,
    )


# Providers whose native price rows are the provider's standard public API
# prices, verified from how Hermes obtains each one (25 Nov 2026): openrouter
# and ai-gateway publish unauthenticated public /v1/models catalogs (fetched
# with no API key), and fireworks/deepinfra rows are derived from the
# provider's public model-catalog pricing metadata. A row from these sources
# may back the standard list valuation even without an "original" block.
# Every other native source is credential-scoped — nous applies an
# account-wide credits discount and only its "original" block evidences the
# undiscounted price — so without "original" they price the effective basis
# only and never stand in for the standard list valuation.
NATIVE_PUBLIC_LIST_SOURCES = frozenset(
    {"openrouter", "ai-gateway", "fireworks", "deepinfra"})


def _support_status(provider: str) -> Optional[bool]:
    """Whether the host resolver serves a native source for this provider.

    ``True``/``False`` are definitive verdicts; ``None`` means it cannot be
    established (internals unavailable), or that a resolver was injected and
    therefore carries no support metadata.
    """
    if _resolver is not _real_resolver:
        return None
    return _has_native_fetcher(provider)


def covers_provider(provider: str) -> bool:
    """Whether a native price source serves this provider at all.

    The published catalogue not naming a provider is not itself a gap: the
    native layer may price it (Nous, whose rates models.dev does not carry).
    Callers use this to tell "no source knows this provider" apart from "this
    model has no published price".

    Only a DEFINITIVE "no native fetcher" answers absence. An empty snapshot
    proves nothing — the fetch may have failed or returned nothing this window,
    and a supported provider must never be reported as uncovered because of a
    temporary outage. Unknown support status is treated the same way: absence
    is never inferred from it.
    """
    route = (provider or "").strip()
    if not route:
        return False
    # Same fetch policy as a price lookup; the TTL cache makes the repeat call
    # cheap, and a cold process must not mistake "not fetched yet" for absence.
    if _native_rates(route, allow_fetch=True):
        return True
    return _support_status(route) is not False


def lookup(provider: str, model: str, *, allow_fetch: bool = True) -> Optional[NativeRate]:
    """One route's provider-native price row, by explicit model identity.

    Exact ids match exactly; a namespaced id may also match its bare suffix,
    mirroring the catalogue's own two-candidate convention. ``None`` when the
    provider has no native source, the model is absent, or the host resolver
    is unavailable — callers keep their existing unpriced handling.
    """
    route = (provider or "").strip()
    name = (model or "").strip()
    if not route or not name:
        return None
    rows = _native_rates(route, allow_fetch=allow_fetch)
    if not rows:
        return None
    for candidate in (name, name.split("/")[-1] if "/" in name else name):
        row = rows.get(candidate)
        if row is not None:
            # Hermes rows carry no evidence timestamp of their own, so the
            # freshness is honestly unknown ("") rather than stamped with the
            # lookup time, which would present cached rows as freshly fetched.
            return _row_rate(route, candidate, row, "")
    return None

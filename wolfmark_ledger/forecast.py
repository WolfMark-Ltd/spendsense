"""Evidence-only monthly budget calculations, with local calendar boundaries.

Estimated usage value reuses strict per-call catalogue pricing. The current
collector supplies token accounting, not per-call charges; its adapter leaves
actual metered amounts unknown. ``evaluate`` also
accepts explicit charge evidence for deterministic validation and a future
provider-confirmed charge adapter; catalogue prices never fill that field.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import math
import time
import threading
from collections import OrderedDict
from dataclasses import is_dataclass, fields as dataclass_fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import budgets, economics, membership, store
from .aggregate import _billing_class, route_billing_status
from .db import LedgerUnavailable
from .expenditure import FAILED_OUTCOMES, call_expenditure
from .pricing import RateMemo, _amount as _per_mtok_amount, _effective_rate, load_catalogue, price, resolve_rate

RANK = {'normal': 0, 'info': 1, 'warning': 2, 'exceeded': 3}
_PRICE_CACHE_MAX_ENTRIES = 8192
_PRICE_CACHE = OrderedDict()
_PRICE_CACHE_LOCK = threading.Lock()
_PRICE_CACHE_REVISION = None


def _freeze(value):
    """Convert catalogue and ledger values into stable, hashable cache keys."""
    if isinstance(value, dict):
        pairs = [(_freeze(key), _freeze(item)) for key, item in value.items()]
        return tuple(sorted(pairs, key=lambda pair: repr(pair[0])))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return tuple(sorted((_freeze(item) for item in value), key=repr))
    if is_dataclass(value):
        return (type(value).__qualname__, tuple((field.name, _freeze(getattr(value, field.name)))
                                                for field in dataclass_fields(value)))
    try:
        hash(value)
    except TypeError:
        return repr(value)
    return value


def _catalogue_revision(book) -> bytes:
    """Fingerprint all pricing and provenance data that can affect a call."""
    content = (book.source, book.confidence, book.as_of, book.version,
               _freeze(book.providers), _freeze(book.official))
    encoded = json.dumps(content, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.blake2b(encoded, digest_size=16).digest()


def _cached_per_call_value(item: dict, book, revision: bytes,
                           rate_memo: RateMemo | None = None) -> float | None:
    """Reuse one call's price only while its ledger and catalogue evidence match."""
    global _PRICE_CACHE_REVISION
    key = (revision, _freeze(item))
    with _PRICE_CACHE_LOCK:
        if revision != _PRICE_CACHE_REVISION:
            _PRICE_CACHE.clear()
            _PRICE_CACHE_REVISION = revision
        if key in _PRICE_CACHE:
            _PRICE_CACHE.move_to_end(key)
            return _PRICE_CACHE[key]
    value = _per_call_value(item, book, rate_memo=rate_memo)
    with _PRICE_CACHE_LOCK:
        _PRICE_CACHE[key] = value
        _PRICE_CACHE.move_to_end(key)
        while len(_PRICE_CACHE) > _PRICE_CACHE_MAX_ENTRIES:
            _PRICE_CACHE.popitem(last=False)
    return value


def cycle_bounds(budget: dict, now: float) -> dict:
    """Resolve half-open monthly boundaries in the configured timezone."""
    zone = ZoneInfo(budget['timezone'])
    moment = datetime.fromtimestamp(now, zone)

    def anchor(year, month):
        """Clamp the reset day to the selected calendar month."""
        return datetime(year, month, min(budget['cycle_day'], calendar.monthrange(year, month)[1]), tzinfo=zone)

    start = anchor(moment.year, moment.month)
    if moment < start:
        start = anchor(moment.year - 1, 12) if moment.month == 1 else anchor(moment.year, moment.month - 1)
    end = anchor(start.year + 1, 1) if start.month == 12 else anchor(start.year, start.month + 1)
    return {'id': start.isoformat(), 'start': start.isoformat(), 'end': end.isoformat(),
            'since': start.timestamp(), 'until': end.timestamp(), 'timezone': budget['timezone']}


def _amount(row):
    """Accept only finite, non-negative amounts explicitly marked actual metered."""
    value = row.get('actual_metered_usd')
    if row.get('measurement') != 'actual_metered' or type(value) not in (int, float):
        return None
    try:
        return value if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def _matches(row, budget):
    """Apply exact route and model filters without combining overlapping limits."""
    return ((budget['scope'] == 'total' or row.get('provider') == budget.get('provider'))
            and (budget['scope'] != 'model_route' or row.get('model') == budget.get('model')))


def evaluate(budget: dict, rows: list[dict], *, now: float, observed_since: float | None,
             ledger_available: bool = True, fx: dict | None = None) -> dict:
    """Calculate one limit; unknown evidence is never zero or an invoice.

    Forecasts require 3 active days and 100% charge AND price coverage in their
    sample. Burn averages include inactive observed days, never just active days.
    Each budget selects actual metered OR API-equivalent value, never both.
    """
    cycle = cycle_bounds(budget, now)
    zone = ZoneInfo(budget['timezone'])
    current = datetime.fromtimestamp(now, zone)
    selected = []
    seen = set()
    for row in rows:
        if not _matches(row, budget) or row['ts'] > now:
            continue
        # One recorded physical attempt, even if an adapter repeats it.
        event_id = row.get('event_id')
        if event_id and event_id in seen:
            continue
        if event_id:
            seen.add(event_id)
        selected.append(row)
    cycle_rows = [r for r in selected if cycle['since'] <= r['ts'] < cycle['until']]
    estimated = budget['measurement'] == 'api_equivalent'
    def measured(row):
        """Select one measurement type without filling its gaps from another."""
        if estimated:
            value = row.get('list_usd')
            return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 and row.get('outcome') == 'ok' else None
        return _amount(row)
    charges = [measured(r) for r in cycle_rows]
    known = [v for v in charges if v is not None]
    complete = bool(ledger_available and observed_since is not None and observed_since <= cycle['since']
                    and len(known) == len(cycle_rows)
                    and not any(r.get('list_estimated' if estimated else 'expenditure_estimated')
                                for r in cycle_rows))
    conversion = 1.0 if budget['currency'] == 'USD' else None
    citation = None
    if conversion is None and fx and not fx.get('error'):
        rate = next((r for r in fx.get('rates', []) if r['currency'] == budget['currency']), None)
        rate_at = membership._epoch(rate['as_of']) if rate else None
        if rate and rate_at is not None and math.isfinite(rate_at) and rate_at <= now:
            candidate = 1.0 / rate['usd_per_unit']
            if math.isfinite(candidate) and math.isfinite(sum(known) * candidate):
                conversion = candidate
                citation = {k: rate[k] for k in ('currency', 'usd_per_unit', 'as_of', 'source')}
    spend = round(sum(known) * conversion, 6) if conversion is not None and (known or complete) else None
    state = budgets.level(spend, budget)
    if not complete and state == 'normal':
        state = 'unavailable'
    result = {'id': budget['id'], 'budget': budget, 'budget_rev': budgets.revision(budget),
              'cycle': cycle, 'measurement': budget['measurement'], 'spend': spend,
              'remaining': round(budget['amount'] - spend, 6) if spend is not None and complete else None,
              'percentage': spend / budget['amount'] * 100 if spend is not None else None,
              'complete': complete, 'level': state, 'fx': citation,
              'coverage': {'calls': len(cycle_rows), 'measured_calls': len(known),
                           'measurement_coverage': len(known) / len(cycle_rows) if cycle_rows else None,
                           'observed_since': observed_since, 'cycle_observed': bool(observed_since is not None and observed_since <= cycle['since']),
                           'priced_calls': sum(r.get('list_usd') is not None for r in cycle_rows)},
              'forecast': {'available': False, 'reason': 'ledger_unavailable', 'burn_7': None,
                           'burn_30': None, 'projected': None, 'breach_date': None,
                           'days_remaining': None, 'trend': None, 'samples': {}}}
    forecast = result['forecast']
    if not budget['enabled']:
        forecast['reason'] = 'disabled'
        return result
    if not ledger_available:
        return result
    if observed_since is None:
        forecast['reason'] = 'insufficient_days'
        return result
    if conversion is None:
        forecast['reason'] = 'currency_unavailable'
        return result
    for days in (7, 30):
        # Resolve midnight in the named zone; DST changes elapsed seconds but
        # never removes or duplicates a calendar day in a daily average.
        first_day = current.date() - timedelta(days=days - 1)
        midnight = datetime.combine(first_day, datetime.min.time(), zone).timestamp()
        start = max(midnight, observed_since)
        sample = [r for r in selected if start <= r['ts'] <= now]
        active = len({datetime.fromtimestamp(r['ts'], zone).date() for r in sample})
        priced = sum(r.get('list_usd') is not None and r.get('outcome') == 'ok' for r in sample)
        actual = [measured(r) for r in sample]
        metered = sum(v is not None for v in actual)
        # Fractional local calendar day avoids treating a partial first/today
        # as a full day. UTC timestamp subtraction alone miscounts DST days.
        def calendar_position(ts):
            """Express local wall time as calendar days rather than elapsed DST hours."""
            dt = datetime.fromtimestamp(ts, zone)
            return dt.date().toordinal() + (dt.hour * 3600 + dt.minute * 60 + dt.second) / 86400
        span = max(0, calendar_position(now) - calendar_position(start))
        samples = {'calls': len(sample), 'active_days': active, 'observed_days': round(span, 4),
                   'measured_calls': metered, 'priced_calls': priced,
                   'priced_coverage': priced / len(sample) if sample else 0,
                   'measurement_coverage': metered / len(sample) if sample else 0,
                   'since': datetime.fromtimestamp(start, zone).isoformat()}
        forecast['samples'][str(days)] = samples
        if (active >= 3 and sample and priced == metered == len(sample)
                and not any(r.get('list_estimated' if estimated else 'expenditure_estimated')
                                for r in sample)
                and span > 0):
            forecast[f'burn_{days}'] = sum(actual) * conversion / span
    sample = forecast['samples']['30']
    if sample['active_days'] < 3:
        forecast['reason'] = 'insufficient_days'
    elif sample['measurement_coverage'] < 1:
        forecast['reason'] = 'incomplete_pricing' if estimated else 'metered_unavailable'
    elif sample['priced_coverage'] < 1:
        forecast['reason'] = 'incomplete_pricing'
    elif not complete:
        forecast['reason'] = 'incomplete_cycle'
    elif forecast['burn_30'] is None:
        forecast['reason'] = 'insufficient_days'
    else:
        burn = forecast['burn_30']
        end = datetime.fromisoformat(cycle['end'])
        remaining_days = max(0, (end.date() - current.date()).days
                             - (current.hour * 3600 + current.minute * 60 + current.second) / 86400)
        forecast.update(available=True, reason=None,
                        projected=round(spend + burn * remaining_days, 6))
        if burn > 0:
            runway = max(0, budget['amount'] - spend) / burn
            forecast['days_remaining'] = round(runway, 2)
            # Date-only prediction intentionally avoids spurious time precision.
            if runway < remaining_days:
                forecast['breach_date'] = (current + timedelta(days=runway)).date().isoformat()
        elif spend >= budget['amount']:
            forecast['breach_date'] = current.date().isoformat()
        if forecast['burn_7'] is not None and burn > 0:
            ratio = forecast['burn_7'] / burn
            forecast['trend'] = 'accelerating' if ratio > 1.1 else 'slowing' if ratio < .9 else 'steady'
    # Explain missing actual evidence first, even for sparse histories.
    if cycle_rows and not known:
        forecast['reason'] = 'incomplete_pricing' if estimated else 'metered_unavailable'
    return result


def _per_call_value(item: dict, book, rate_memo: RateMemo | None = None) -> float | None:
    """Price one recorded attempt at its applicable rate, never an upper bound.

    Keep shared analytics and pricing unchanged. A request ordinal
    is not a call count; each call-store row supplies its own token buckets.
    """
    if str(item.get('outcome') or 'ok') in ('error', 'missing_usage'):
        return None
    fields = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')
    if any(type(item.get(key)) is not int or item[key] < 0 for key in fields):
        return None
    prompt = item['input_tokens'] + item['cache_read_tokens'] + item['cache_write_tokens']
    total = prompt + item['output_tokens']
    # Old stores/fixtures may omit aggregate counters (zero). Reported totals
    # must agree with the buckets; never pick a cheaper tier from conflicting data.
    if (not total or item.get('prompt_tokens') not in (None, 0, prompt)
            or item.get('total_tokens') not in (None, 0, total)):
        return None
    if rate_memo is None:
        lookup = book.lookup(str(item.get('provider') or '').strip(),
                             str(item.get('model') or '').strip(), at=item['ts'])
    else:
        if rate_memo.catalogue is not book:
            raise ValueError("RateMemo was built for a different catalogue")
        lookup = rate_memo.lookup(str(item.get('provider') or '').strip(),
                                  str(item.get('model') or '').strip(), at=item['ts'])
    if lookup is None:
        return None
    provisional_tokens = {'cache_read': item['cache_read_tokens'],
                          'cache_write': item['cache_write_tokens']}
    if any(bucket in getattr(lookup, 'provisional', ()) and count > 0
           for bucket, count in provisional_tokens.items()):
        return None
    effective, _ = _effective_rate(lookup.rate, prompt)
    priced = price(effective, **{key: item[key] for key in fields}, calls=1)
    # A missing used cache price keeps price()'s input-rate estimate, the
    # same qualified estimate the aggregate publishes, rather than blanking
    # a charged route's metered figure.
    return priced.usd


def _metered_per_call_value(item: dict, book, rate_memo: RateMemo | None = None,
                            ) -> float | None:
    """One recorded attempt at the provider's own billed (effective) rates.

    The native leg of the shared expenditure calculation — the provider's
    own rows, the applicable account-level rates even when a catalogue card
    lists the same model. A cache component with no published price is
    estimated at the input rate, exactly as the aggregate resolves it. The
    catalogue fallback, the subscription-included class
    and recorded-debit precedence are applied there so every surface shares
    one result.
    """
    if str(item.get('outcome') or 'ok') in ('error', 'missing_usage'):
        return None
    fields = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')
    if any(type(item.get(key)) is not int or item[key] < 0 for key in fields):
        return None
    prompt = item['input_tokens'] + item['cache_read_tokens'] + item['cache_write_tokens']
    total = prompt + item['output_tokens']
    # The same counter-consistency refusal as the list valuation: old stores
    # with conflicting aggregates are never repriced from partial buckets.
    if (not total or item.get('prompt_tokens') not in (None, 0, prompt)
            or item.get('total_tokens') not in (None, 0, total)):
        return None
    from . import provider_native
    if rate_memo is None:
        native = provider_native.lookup(str(item.get('provider') or '').strip(),
                                        str(item.get('model') or '').strip(),
                                        allow_fetch=True)
    else:
        native = rate_memo.native(str(item.get('provider') or '').strip(),
                                  str(item.get('model') or '').strip(),
                                  allow_fetch=True)
    if native is None:
        return None
    erate = native.effective_rate()
    # A cache component with no published rate is estimated at the input
    # rate by _per_mtok_amount, matching the aggregate's expenditure leg:
    # a charged route with cache writes still carries an estimated figure.
    if erate.input is None or erate.output is None:
        return None
    amount, _ = _per_mtok_amount(erate, item['input_tokens'], item['output_tokens'],
                                 item['cache_read_tokens'], item['cache_write_tokens'])
    return amount


def build_report(*, path: Path | str | None = None, event_db_path=None, now=None,
                 catalogue=None, fx_path=None, state_db_path=None,
                 route_arrangements=None) -> dict:
    """Build monthly status from local evidence, skipping ledger work for session-only limits."""
    now = time.time() if now is None else now
    doc = budgets.load(path)
    statuses = route_billing_status(state_db_path)
    if route_arrangements:
        # Membership-resolved route arrangements are authoritative for the
        # expenditure class: a validly-owned 'included' route costs nothing
        # extra, regardless of the model used on it.
        statuses.setdefault("routes", {}).update(
            {str(route).strip().lower(): str(cls)
             for route, cls in route_arrangements.items() if cls == "included"})
    monthly = [b for b in doc['budgets'] if b['scope'] != 'session']
    if not monthly:
        return {'ok': True, **doc, 'statuses': [],
                'generated_at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
                'charge_evidence_supported': False}
    rows = []
    observed_since = None
    available = False
    try:
        conn = store.connect_reader(event_db_path)
        try:
            if conn is not None:
                info = store.recording_info(conn, now=now)
                # A baseline is observation evidence; first usage is only a
                # lower bound when an older store has no baseline.
                observed_since = info['baseline_at'] or info['since']
                starts = [cycle_bounds(b, now)['since'] for b in monthly]
                since = min(starts + [now - 32 * 86400])
                raw = store.query_calls(conn, since=since, until=now, now=now)
                book = catalogue if catalogue is not None else load_catalogue()
                memo = RateMemo(book)
                cache_prices = len(raw) <= _PRICE_CACHE_MAX_ENTRIES
                revision = _catalogue_revision(book) if cache_prices else None
                for item in raw:
                    list_usd = (_cached_per_call_value(item, book, revision, memo)
                                if cache_prices
                                else _per_call_value(item, book, rate_memo=memo))
                    # Shared billing-aware expenditure: the provider's own
                    # billed (effective) rates first — computed for every row
                    # regardless of the list-price cache, since resolve caches
                    # per provider — the catalogue rate as the applicable
                    # fallback for catalogue-priced providers, and a measured
                    # zero for subscription-included routes.
                    effective_usd = _metered_per_call_value(item, book, rate_memo=memo)
                    provider = str(item.get('provider') or '').strip()
                    model = str(item.get('model') or '').strip()
                    row_class = _billing_class(statuses, provider, model)
                    metered_usd, metered_basis = call_expenditure(
                        billing_class=row_class, native_effective_usd=effective_usd,
                        catalogue_usd=list_usd,
                        failed=str(item.get('outcome') or '') in FAILED_OUTCOMES,
                        tokens=max(
                            sum(int(item.get(key) or 0) for key in (
                                'input_tokens', 'output_tokens', 'cache_read_tokens',
                                'cache_write_tokens')),
                            *(int(item.get(key) or 0) for key in (
                                'reasoning_tokens', 'prompt_tokens', 'total_tokens'))),
                        usage_reported=item.get('usage_reported'))
                    # An input-rate-estimated cache component keeps the
                    # spend figure visible but never counts as complete
                    # pricing evidence for budgets or forecasts.
                    estimated_component = False
                    if metered_basis == 'effective':
                        native_row = memo.native(provider, model, allow_fetch=True)
                        if native_row is not None:
                            er = native_row.effective_rate()
                            estimated_component = bool(
                                (item['cache_write_tokens'] > 0 and er.cache_write is None)
                                or (item['cache_read_tokens'] > 0 and er.cache_read is None))
                    list_estimated = False
                    if list_usd is not None:
                        # Whichever measurement a budget selects, an
                        # input-rate fallback inside list_usd is estimated
                        # evidence, checked at the call's context tier.
                        hit = memo.lookup(provider, model, at=item['ts'])
                        if hit is not None:
                            prompt = (item['input_tokens']
                                      + item['cache_read_tokens']
                                      + item['cache_write_tokens'])
                            tiered, _ = _effective_rate(hit.rate, prompt)
                            list_estimated = bool(
                                (item['cache_write_tokens'] > 0 and tiered.cache_write is None)
                                or (item['cache_read_tokens'] > 0 and tiered.cache_read is None))
                    if metered_basis == 'catalogue':
                        estimated_component = list_estimated
                    rows.append({**item, 'list_usd': list_usd,
                                 'expenditure_usd': metered_usd,
                                 'expenditure_basis': metered_basis,
                                 'expenditure_estimated': estimated_component,
                                 'list_estimated': list_estimated,
                                 'actual_metered_usd': metered_usd,
                                 'measurement': 'actual_metered' if metered_usd is not None else 'unknown'})
                available = True
        finally:
            if conn is not None:
                conn.close()
    except LedgerUnavailable:
        pass
    fx = economics.load_fx(fx_path) if any(b['currency'] != 'USD' for b in monthly) else None
    results = [evaluate(b, rows, now=now, observed_since=observed_since,
                        ledger_available=available, fx=fx) for b in monthly]
    for result in results:
        dismissal = doc['dismissals'].get(result['id'], {})
        result['dismissed'] = (dismissal.get('cycle') == result['cycle']['id']
                               and dismissal.get('budget_rev') == result['budget_rev']
                               and RANK.get(dismissal.get('level'), -1) >= RANK.get(result['level'], 99))
    return {'ok': True, **doc, 'statuses': results, 'generated_at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
            'charge_evidence_supported': False}

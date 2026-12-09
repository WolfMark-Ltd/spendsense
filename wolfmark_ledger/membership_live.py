"""Optional central membership-plan catalogue ("Spend Sense Live Updates").

Mirrors the Model News central-feed discipline from :mod:`wolfmark_ledger.news`
one level down: the bundled ``catalogue/plans.json`` is always the default,
and nothing here touches the network unless the user opts into Live Updates.
When enabled, one unauthenticated HTTPS GET fetches the public, versioned
plans feed (no user data sent); the parsed catalogue is validated with the
same loader as the bundled file, cached atomically on disk, and served in
place of the bundled copy. Any fetch or validation failure keeps the
previous cache and is reported in the payload — personal fees, selected
plans and stored memberships are never altered by this module.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from typing import Any, Mapping, Optional
from urllib.request import Request

from . import membership as mem
from . import news as news_mod
from .filelock import locked as _locked
from .pinned_http import open_pinned
# The cache helpers live in wolfmark_ledger.news so the two feeds share one
# atomic read/write discipline rather than a copy that could drift.
from .news import _atomic_write_json, _now_iso, _read_json, _resolve

log = logging.getLogger(__name__)

PLANS_FEED_VERSION = 1
FEED_URL = "https://spendsense.wolfmark.co.uk/feed/v1/plans.json"
FEED_TIMEOUT = 10.0
FEED_MAX_BYTES = 256 * 1024
FEED_CACHE_SECONDS = 6 * 3600
FEED_RETRY_SECONDS = 3600
FEED_MAX_ITEMS = 200
CACHE_NAME = "plans-feed-cache.json"

_BACKGROUND_LOCK = Lock()
_BACKGROUND_REFRESHES: set[str] = set()
_BACKGROUND_LAST_ATTEMPT: dict[str, float] = {}


def cache_path(data_dir: Optional[Path | str] = None) -> Path:
    """Location of the cached central plans catalogue."""
    return _resolve(CACHE_NAME, data_dir)


def validate_feed(raw: Any) -> tuple[Optional[dict[str, Any]], list[str]]:
    """Validate a downloaded plans feed.

    Returns ``(book, problems)`` where ``book`` is a validated plan
    catalogue in the same shape :func:`membership.load_plan_catalogue`
    returns, or ``None`` when the feed is unusable.
    """
    if not isinstance(raw, dict):
        return None, ["plans feed is not an object"]
    if raw.get("version") != PLANS_FEED_VERSION:
        return None, [f"plans feed needs version {PLANS_FEED_VERSION}"]
    plans = raw.get("plans")
    if not isinstance(plans, list):
        return None, ["plans feed has no plans list"]
    problems: list[str] = []
    if len(plans) > FEED_MAX_ITEMS:
        problems.append(f"plans feed truncated to {FEED_MAX_ITEMS} plans")
        raw = {**raw, "plans": plans[:FEED_MAX_ITEMS]}
    try:
        book = mem.load_plan_catalogue(raw)
    except mem.CatalogueError as exc:
        return None, [f"plans feed catalogue invalid: {exc}"]
    return book, problems


# ASCII-only on purpose: ``str.isdigit`` and ``\\d`` accept non-ASCII digits
# (such as superscripts) that ``int()`` then rejects, and ``strptime`` is
# lenient about zero-padding. Catalogue versions are machine-written
# ``YYYY-MM-DD.N``; anything else is uncomparable, never an error.
_VERSION_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})\.([0-9]+)$")


def parse_catalogue_version(value: Any) -> Optional[tuple[int, int, int, int]]:
    """Ordering key for a ``YYYY-MM-DD.N`` catalogue version.

    Returns ``(year, month, day, counter)``, or ``None`` when the value
    is not a strict ASCII calendar version. Anything unparseable is
    uncomparable: callers fail open (keep the existing behaviour) and
    never guess an order. Never raises.
    """
    match = _VERSION_RE.match(str(value or "").strip())
    if not match:
        return None
    try:
        year, month, day, counter = (int(part) for part in match.groups())
        datetime(year, month, day)
    except ValueError:
        # The counter has no length cap, so absurd digit runs exceed
        # int()'s conversion limit; uncomparable, never an error.
        return None
    return (year, month, day, counter)


def compare_catalogue_versions(first: Any, second: Any) -> Optional[int]:
    """Three-way catalogue order: -1, 0 or 1.

    Returns ``None`` when either side does not parse: unknown means
    unknown, and the caller decides the safe default.
    """
    left = parse_catalogue_version(first)
    right = parse_catalogue_version(second)
    if left is None or right is None:
        return None
    return (left > right) - (left < right)


def central_is_stale(central_book: Optional[Mapping[str, Any]],
                     bundled_book: Optional[Mapping[str, Any]]) -> bool:
    """True only when the central copy is proven older than bundled.

    Missing books, missing versions and unparseable versions all answer
    False: the safeguard holds a live copy back only on proof, and every
    other case keeps the long-standing selection behaviour.
    """
    central = central_book.get("catalogue_version") \
        if isinstance(central_book, Mapping) else None
    bundled = bundled_book.get("catalogue_version") \
        if isinstance(bundled_book, Mapping) else None
    return compare_catalogue_versions(central, bundled) == -1


def load_cache(path: Optional[Path | str] = None) -> dict[str, Any]:
    """Read the cached central plans catalogue. Never raises."""
    target = Path(path) if path else cache_path()
    cached, cache_error = _read_json(target)
    if cached is None:
        return {"book": None, "fetched_at": "", "state": "never",
                "error": cache_error}
    book = cached.get("book")
    if book is not None and not isinstance(book, dict):
        return {"book": None, "fetched_at": "", "state": "never",
                "error": f"unreadable: {target.name}"}
    return {"book": book, "fetched_at": str(cached.get("fetched_at") or ""),
            "checked_at": str(cached.get("checked_at") or ""),
            "state": str(cached.get("state") or "never"),
            "error": str(cached.get("error") or "")}


def refresh_is_due(*, data_dir: Optional[Path | str] = None,
                   settings: Optional[Mapping[str, Any]] = None,
                   now: Optional[float] = None) -> bool:
    import time as _time

    enabled = (settings if isinstance(settings, Mapping) else
               news_mod.load_settings(news_mod.settings_path(data_dir))
               ).get("live_updates") is True
    if not enabled:
        return False
    moment = now if now is not None else _time.time()
    cached = load_cache(cache_path(data_dir))
    failed = cached.get("state") in {"error", "stale"}
    stamp = cached.get("checked_at") or cached.get("fetched_at")
    if failed:
        if stamp:
            try:
                if 0 <= moment - datetime.fromisoformat(stamp).timestamp() < FEED_RETRY_SECONDS:
                    return False
            except (TypeError, ValueError):
                pass
        return True
    if not cached.get("book") or not cached.get("fetched_at"):
        return True
    try:
        age = moment - datetime.fromisoformat(stamp or cached["fetched_at"]).timestamp()
    except (TypeError, ValueError):
        age = FEED_CACHE_SECONDS + 1
    return not (0 <= age < FEED_CACHE_SECONDS)


def refresh_pending(data_dir: Optional[Path | str] = None) -> bool:
    key = str(cache_path(data_dir).resolve())
    with _BACKGROUND_LOCK:
        return key in _BACKGROUND_REFRESHES


def queue_due_refresh(*, data_dir: Optional[Path | str] = None) -> bool:
    if not refresh_is_due(data_dir=data_dir):
        return refresh_pending(data_dir)
    key = str(cache_path(data_dir).resolve())
    with _BACKGROUND_LOCK:
        if key in _BACKGROUND_REFRESHES:
            return True
        last_attempt = _BACKGROUND_LAST_ATTEMPT.get(key)
        if (last_attempt is not None
                and monotonic() - last_attempt < FEED_RETRY_SECONDS):
            return False
        _BACKGROUND_REFRESHES.add(key)
    try:
        thread = Thread(target=_background_refresh, args=(key, data_dir),
                        name="spend-sense-plans-refresh", daemon=True)
        thread.start()
    except Exception:  # noqa: BLE001 - a refresh must never fail the cached read
        with _BACKGROUND_LOCK:
            _BACKGROUND_REFRESHES.discard(key)
        log.warning("spend-sense: plans background refresh could not start")
        return False
    return True


def _background_refresh(key: str, data_dir: Optional[Path | str]) -> None:
    with _BACKGROUND_LOCK:
        _BACKGROUND_LAST_ATTEMPT[key] = monotonic()
    try:
        fetch_central(data_dir=data_dir)
    except Exception:  # noqa: BLE001 - preserve the local catalogue on every failure
        log.warning("spend-sense: plans background refresh failed")
    finally:
        with _BACKGROUND_LOCK:
            _BACKGROUND_REFRESHES.discard(key)


def fetch_central(*, data_dir: Optional[Path | str] = None,
                 settings: Optional[Mapping[str, Any]] = None,
                 now: Optional[float] = None,
                 force: bool = False) -> dict[str, Any]:
    """Fetch the central plans feed when Live Updates is on and due.

    Sends an unauthenticated GET with static headers only: no user IDs,
    accounts, credentials, model lists, usage or tracking tokens. Returns
    ``{"book", "fetched_at", "state", "error"}`` with the same state
    vocabulary as the news central fetch: ``ok``, ``stale``, ``error``,
    ``disabled`` or ``disabled_cached``. Any failure keeps the previous
    cache and reports the error; the bundled catalogue is unaffected.
    ``FEED_TIMEOUT`` bounds the whole download. A separate refresh lock
    serialises fetch attempts while leaving the plans-cache lock free for
    readers and writers during network I/O. After a successful download,
    the cache is re-checked under its lock so an older catalogue cannot
    replace newer data.
    """
    import time as _time

    moment = now if now is not None else _time.time()
    enabled = (settings if isinstance(settings, Mapping) else
               news_mod.load_settings(news_mod.settings_path(data_dir))
               ).get("live_updates") is True
    target = cache_path(data_dir)
    if not enabled:
        cached = load_cache(target)
        if isinstance(cached.get("book"), dict) and cached["book"]:
            return {"book": cached["book"], "fetched_at": cached["fetched_at"],
                    "state": "disabled_cached", "error": ""}
        return {"book": None, "fetched_at": "", "state": "disabled", "error": ""}
    cached = load_cache(target)
    if not force and not refresh_is_due(data_dir=data_dir, settings=settings, now=moment):
        return {"book": cached.get("book"), "fetched_at": cached.get("fetched_at") or "",
                "state": cached.get("state") or "ok", "error": cached.get("error") or ""}
    refresh_lock = target.with_name(target.name + ".refresh")
    with _locked(refresh_lock):
        cached = load_cache(target)
        if not force and not refresh_is_due(data_dir=data_dir, settings=settings, now=moment):
            return {"book": cached.get("book"), "fetched_at": cached.get("fetched_at") or "",
                    "state": cached.get("state") or "ok", "error": cached.get("error") or ""}
        request = Request(FEED_URL, headers={"Accept": "application/json",
                                             "User-Agent": "SpendSense-Plans"})
        fetched: dict[str, Any] = {}
        failure: Optional[Exception] = None
        try:
            with open_pinned(request, timeout=FEED_TIMEOUT, total_timeout=True) as response:
                body = response.read(FEED_MAX_BYTES + 1)
            if len(body) > FEED_MAX_BYTES:
                raise ValueError("feed exceeds the size cap")
            book, problems = validate_feed(json.loads(body.decode("utf-8-sig")))
            if book is None:
                raise ValueError("; ".join(problems) or "invalid feed")
            fetched = {"book": book, "problems": problems}
        except Exception as exc:  # noqa: BLE001 - any fetch failure keeps bundled plans working
            failure = exc
            log.warning("spend-sense: plans feed fetch failed: %s", exc)
        with _locked(target):
            if failure is not None:
                current = load_cache(target)
                current_book = current.get("book")
                cached_book = cached.get("book")
                if (isinstance(current_book, dict) and current_book.get("plans")
                        and (not isinstance(cached_book, dict) or not cached_book.get("plans")
                             or compare_catalogue_versions(
                                 current_book.get("catalogue_version"),
                                 cached_book.get("catalogue_version")) != -1)):
                    if current != cached and current.get("state") == "ok":
                        return {"book": current_book, "fetched_at": current.get("fetched_at") or "",
                                "state": "ok", "error": current.get("error") or ""}
                    cached = current
                payload = {"version": PLANS_FEED_VERSION,
                           "fetched_at": cached.get("fetched_at") or "",
                           "checked_at": _now_iso(moment),
                           "state": "stale" if cached.get("book") else "error",
                           "error": f"central catalogue unavailable ({type(failure).__name__})",
                           "book": cached.get("book")}
            else:
                current = load_cache(target)
                current_book = current.get("book")
                if (isinstance(current_book, dict) and current_book.get("plans")
                        and compare_catalogue_versions(
                            fetched["book"].get("catalogue_version"),
                            current_book.get("catalogue_version")) == -1):
                    payload = {"version": PLANS_FEED_VERSION,
                               "fetched_at": current.get("fetched_at") or "",
                               "checked_at": _now_iso(moment),
                               "state": "ok", "error": "", "book": current_book}
                else:
                    payload = {"version": PLANS_FEED_VERSION,
                               "fetched_at": _now_iso(moment),
                               "checked_at": _now_iso(moment),
                               "state": "ok",
                               "error": "; ".join(fetched["problems"]),
                               "book": fetched["book"]}
            _atomic_write_json(target, payload)
        return {"book": payload["book"], "fetched_at": payload["fetched_at"],
                "state": payload["state"], "error": payload["error"]}

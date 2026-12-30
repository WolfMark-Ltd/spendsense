"""Nous Portal allowance readings through Hermes' public facade.

Nous is not in Hermes' generic account-usage table and its provider
plugin carries no usage hook: the Portal has a dedicated implementation
(``agent/account_usage_nous.py``), so this is a separate path from the
``hermes usage`` CLI probe in :mod:`wolfmark_ledger.discovery`.

Only the public facade is used. The plugin import manifest permits
public names from ``agent.account_usage``; of its Nous re-exports this
module calls exactly one, ``nous_credits_view`` with
``nous_route=False``: the bounded view that reads the signed-in Portal
account with the stored token and never refreshes it. It returns
rendered display lines plus a usage-window flag — display material, not
accounting data. Nothing here parses those lines into figures, imports
a private Portal helper, or touches a credential: the reading stays
bound to whichever Portal account the active Hermes profile is signed
in to, and is stamped with the moment it was read so freshness is
preserved end to end.

The structured snapshot builder (``build_nous_credits_snapshot``) is
also public, but the Portal account object it requires is only
obtainable from an internal getter outside the documented import
list, and the snapshot it builds carries no account identity. Until
Hermes exposes a structured, no-refresh snapshot through the public
facade, structured Nous figures (window percents with scope, split
credit balances) are unavailable to SpendSense and are reported as
unknown rather than reconstructed from rendered text.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import membership as mem

#: The Portal family slug, as Hermes registers the credential slot.
FAMILY = "nous"

_view_failed = False
_view: Optional[Callable[..., Any]] = None


def reset_for_tests() -> None:
    """Clear module state (test isolation only)."""
    global _view_failed, _view
    _view_failed = False
    _view = None


def _facade_view() -> Optional[Callable[..., Any]]:
    """The public bounded Nous view, or None when Hermes is absent."""
    global _view_failed, _view
    if _view is not None:
        return _view
    if _view_failed:
        return None
    try:
        from agent.account_usage import nous_credits_view
    except Exception:
        _view_failed = True
        return None
    _view = nous_credits_view
    return _view


def _same_profile(home: Optional[Path | str]) -> bool:
    """Whether ``home`` is the active Hermes profile (or unspecified).

    The bounded view always reads the active profile's Portal account,
    so a reading taken for any other home would name the wrong account.
    """
    if home is None:
        return True
    try:
        from .discovery import hermes_home

        return Path(home).resolve() == hermes_home().resolve()
    except Exception:
        return False


def reading(*, home: Optional[Path | str] = None, timeout: float = 8.0,
            at: Optional[float] = None) -> dict[str, Any]:
    """One bounded Nous Portal reading for the active profile.

    Returns the probe shape :func:`discovery.native_snapshot` returns —
    ``{"state", "snapshot", "reason"}``. The snapshot carries the
    provider's rendered lines verbatim in ``details`` (bounded to the
    native-reading limits), no windows and no figures: the public
    surface offers none without parsing display text. ``fetched_at``
    is the read instant; :func:`membership.native_usage` turns an old
    or missing stamp into ``stale``, and an empty read into
    ``unavailable`` — never into zero.
    """
    if not _same_profile(home):
        return {"state": "unavailable", "snapshot": None,
                "reason": "Nous Portal readings are bound to the active Hermes profile"}
    view = _facade_view()
    if view is None:
        return {"state": "unsupported", "snapshot": None,
                "reason": "Hermes' public Nous Portal view is unavailable in this process"}
    try:
        lines, is_window = view(nous_route=False, timeout=timeout)
    except Exception:
        return {"state": "unavailable", "snapshot": None,
                "reason": "the Nous Portal read failed"}
    details = [line for line in (lines or [])
               if isinstance(line, str) and len(line) <= mem.NATIVE_MAX_TEXT
               ][:mem.NATIVE_MAX_DETAILS]
    if not details:
        # The bounded view fails open: signed out, an expired sign-in and
        # a failed portal read all answer empty. None of them is a zero
        # balance, and the surface cannot tell them apart.
        return {"state": "unavailable", "snapshot": None,
                "reason": "no Nous Portal reading for the signed-in account "
                          "(signed out, expired sign-in, or the read failed)"}
    moment = time.time() if at is None else at
    snapshot = {
        "provider": FAMILY,
        "source": "portal",
        "title": "Nous credits",
        "plan": None,
        "identity": None,
        "fetched_at": datetime.fromtimestamp(moment, tz=timezone.utc)
        .isoformat().replace("+00:00", "Z"),
        "windows": [],
        "details": details,
        "usage_window": bool(is_window),
        "unavailable_reason": None,
    }
    return {"state": "ok", "snapshot": snapshot, "reason": ""}

"""Observer-only per-call collector.

Registers three Hermes observer hooks and writes minimal accounting metadata to
the plugin-owned SQLite store. Every callback is fail-open: an error is logged
at debug level and the agent continues.

No prompt, response, request body, header or credential is read or stored.
"""

from __future__ import annotations

import hashlib
import logging
import math
from urllib.parse import urlsplit
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

try:
    from . import store
except ImportError:  # isolated capability probe loads collector as top-level
    import store  # type: ignore

log = logging.getLogger(__name__)

_HOOKS = ("post_api_request", "post_auxiliary_call", "api_request_error")


def install(ctx: Any) -> None:
    """Register the hooks. Missing support or a storage error never blocks Hermes."""
    register = getattr(ctx, "register_hook", None)
    if not callable(register):
        log.debug("spendsense: ctx.register_hook unavailable; collector disabled")
        return
    # Capture the cumulative baseline before hooks can record events, so
    # reconciliation compares like with like. One small read; failure is
    # non-fatal.
    try:
        store.bootstrap()
    except Exception:
        log.debug("spendsense: baseline bootstrap failed")
    else:
        try:
            store.prune_existing(max_seconds=1.0)
        except Exception:
            log.debug("spendsense: startup retention maintenance failed")
    for name in _HOOKS:
        try:
            register(name, _HANDLERS[name])
        except Exception:
            log.warning("spendsense: could not register %s; continuing", name)
    register_idle_task = getattr(ctx, "register_idle_task", None)
    if callable(register_idle_task):
        try:
            register_idle_task(
                "usage-retention",
                _run_idle_retention,
                interval_hours=6,
                min_idle_hours=0,
                first_run="immediate",
            )
        except Exception:
            log.debug("spendsense: idle retention maintenance could not be registered")


def _run_idle_retention(_run: Any) -> str:
    try:
        deleted = store.prune_existing(max_seconds=3.0)
    except Exception:
        log.warning("spendsense: idle retention maintenance failed")
        raise RuntimeError("usage retention maintenance failed") from None
    return f"removed {deleted} expired usage rows" if deleted else "no expired usage rows"


def _text(value: Any, limit: int = 160) -> str:
    if value is None:
        return ""
    out = str(value)
    return out[:limit]


def _int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _usage_tokens(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        usage = {}
    input_tokens = _int(usage.get("input_tokens"))
    output_tokens = _int(usage.get("output_tokens"))
    cache_read = _int(usage.get("cache_read_tokens"))
    cache_write = _int(usage.get("cache_write_tokens"))
    reasoning = _int(usage.get("reasoning_tokens"))
    prompt = _int(usage.get("prompt_tokens")) or (input_tokens + cache_read + cache_write)
    total = _int(usage.get("total_tokens")) or (prompt + output_tokens)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "reasoning_tokens": reasoning,
        "prompt_tokens": prompt,
        "total_tokens": total,
    }


def _usage_reported(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0

    counters = {}
    for key in ("input_tokens", "output_tokens", "cache_read_tokens",
                "cache_write_tokens", "reasoning_tokens", "prompt_tokens",
                "total_tokens"):
        if key not in usage:
            continue
        value = usage[key]
        if value is None or isinstance(value, bool):
            return 0
        if isinstance(value, int) and value >= 0:
            counters[key] = value
            continue
        if isinstance(value, float) and value.is_integer() and value >= 0:
            counters[key] = int(value)
            continue
        if isinstance(value, str) and value.strip().isdecimal():
            counters[key] = int(value.strip())
            continue
        return 0

    if any(counters.values()):
        return 1

    required = ("input_tokens", "output_tokens", "cache_read_tokens",
                "cache_write_tokens")
    if not all(key in counters for key in required):
        return 0

    for key in ("cache_read_reported", "cache_write_reported"):
        if key in usage and store.tri_flag(usage[key]) != 1:
            return 0
    return 1


def _usage_provenance(usage: Any) -> dict[str, int | None]:
    """Presence flags the hook supplied. Absent keys mean "not recorded"."""
    if not isinstance(usage, dict):
        return {"cache_read_reported": None, "cache_write_reported": None}
    return {
        "cache_read_reported": store.tri_flag(usage.get("cache_read_reported")),
        "cache_write_reported": store.tri_flag(usage.get("cache_write_reported")),
    }


def _call_class(kind: str, kwargs: dict[str, Any]) -> str | None:
    """``main``/``auxiliary`` when the producer proves it, else ``None``.

    ``post_auxiliary_call`` is auxiliary by construction. For the main-loop
    hook, an empty ``aux_task`` counts as main **only when the key is present**:
    its presence is the producer's promise that every non-main path labels
    itself. A build that does not send the key leaves the row unclassified.
    """
    if kind == "aux":
        return "auxiliary"
    if "aux_task" not in kwargs:
        return None
    return "auxiliary" if _text(kwargs.get("aux_task"), 64) else "main"


def _event_id(kind: str, kwargs: dict[str, Any]) -> str:
    raw_id = _text(kwargs.get("api_request_id"), 200)
    if raw_id:
        return f"{kind}:{raw_id}"
    parts = [
        kind,
        _text(kwargs.get("session_id"), 128),
        _text(kwargs.get("task_id"), 128),
        _text(kwargs.get("turn_id"), 128),
        _text(kwargs.get("api_call_count"), 32),
        _text(kwargs.get("started_at"), 32),
        _text(kwargs.get("ended_at"), 32),
        _text(kwargs.get("model"), 160),
        _text(kwargs.get("provider"), 80),
        _text(kwargs.get("aux_task"), 64),
    ]
    material = "|".join(parts)
    if not any(parts[1:]):
        return f"{kind}:fallback:{uuid.uuid4().hex}"
    return f"{kind}:fallback:{hashlib.sha256(material.encode('utf-8')).hexdigest()[:32]}"


# Only standard classifications are retained; untrusted error text can contain
# provider messages, credentials or user content and must not enter the ledger.
_SAFE_ERROR_TYPES = frozenset({
    "RateLimitError", "ConnectionError", "TimeoutError", "APIConnectionError",
    "APITimeoutError", "APIError", "APIStatusError", "AuthenticationError",
    "PermissionDeniedError", "BadRequestError", "InternalServerError",
    "ContentPolicyBlocked", "InvalidAPIResponse", "plugin_block",
})


def _safe_error_type(value: Any) -> str:
    if value is None or value == "":
        return ""
    return value if isinstance(value, str) and value in _SAFE_ERROR_TYPES else "other"


def _project_snapshot(session_id: str) -> tuple[str | None, str | None]:
    """Capture the session's workspace at callback time, without waiting for a lock.

    This is an association at observation time, not proof of request-start identity.
    Older hosts without these columns simply produce no snapshot.
    """
    if not session_id:
        return None, None
    try:
        from .db import default_db_path
        path = default_db_path()
        if not path.exists():
            return None, None
        conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=0)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
            if not {"cwd", "git_repo_root"} & cols:
                return None, None
            root = "git_repo_root" if "git_repo_root" in cols else "NULL"
            cwd = "cwd" if "cwd" in cols else "NULL"
            row = conn.execute(f"SELECT {root}, {cwd} FROM sessions WHERE id=?", (session_id,)).fetchone()
            if not row:
                return None, None
            if row[0] and str(row[0]).strip():
                return str(row[0]), "repository"
            if row[1] and str(row[1]).strip():
                return str(row[1]), "directory"
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        pass
    return None, None


def _billing_metadata(kwargs):
    # Persist only route classifications, never hosts, paths, headers or keys.
    provider = _text(kwargs.get("provider"), 80)
    if __package__:
        from .discovery import canonical_provider
        family = canonical_provider(provider)
    else:
        family = provider.lower()
    try:
        url = urlsplit(str(kwargs.get("billing_base_url") or kwargs.get("base_url") or provider))
        if url.scheme == "https" and url.netloc.lower() == "api.commandcode.ai" and (
                url.path.rstrip("/") in ("/inference", "/inference/v1")
                or url.path.startswith("/inference/v1/")):
            provider = "commandcode-moat"
        elif (provider == "custom" and url.scheme == "https"
              and url.netloc.lower() == "api.commandcode.ai"
              and url.path in ("/provider/v1", "/provider/v1/")):
            # Both Hermes wire profiles share this endpoint. Without the
            # mode we cannot assign the call to either membership route.
            if kwargs.get("api_mode") == "chat_completions":
                provider = "commandcode"
            elif kwargs.get("api_mode") == "anthropic_messages":
                provider = "commandcode-anthropic"
        elif url.scheme == "https" and url.netloc.lower() == "ai-gateway.vercel.sh":
            if family != "vercel" or "://" in provider:
                provider = "ai-gateway"
            family = "vercel"
    except ValueError:
        pass
    if "://" in provider and any(c in provider for c in ("@", "?", "#")):
        provider = ""
    funding = kwargs.get("funding")
    served = kwargs.get("serving_provider")
    if family == "vercel":
        if isinstance(served, str) and served.strip():
            funding = "included" if served == "token-pass" else "payg"
    if family != "vercel" and kwargs.get("billing_scope") in ("organization", "organisation"):
        funding = "organisation"
    debit = kwargs.get("debit_usd")
    cost = kwargs.get("cost")
    if isinstance(cost, dict):
        if cost.get("status") == "actual" and debit is None:
            debit = cost.get("amount_usd")
        elif cost.get("status") == "included" and funding is None:
            funding = "included"
    return {"provider": provider,
            "funding": funding if funding in ("personal", "credits", "included",
                                               "payg", "organisation") else None,
            "debit_usd": debit if type(debit) in (float, int) and 0 <= debit < math.inf else None}


def _base_record(kind: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    usage = _usage_tokens(kwargs.get("usage"))
    started = kwargs.get("started_at")
    ended = kwargs.get("ended_at")
    ts = ended if isinstance(ended, (int, float)) else started if isinstance(started, (int, float)) else time.time()
    error = kwargs.get("error")
    error_type = kwargs.get("error_type")
    if not error_type and isinstance(error, dict):
        error_type = error.get("type")
    project_path, project_kind = _project_snapshot(_text(kwargs.get("session_id"), 128))
    status = kwargs.get("status_code")
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    return {
        "event_id": _event_id(kind, kwargs),
        "ts": float(ts),
        "started_at": float(started) if isinstance(started, (int, float)) else None,
        "ended_at": float(ended) if isinstance(ended, (int, float)) else None,
        "session_id": _text(kwargs.get("session_id"), 128),
        "project_path": project_path,
        "project_kind": project_kind,
        "task_id": _text(kwargs.get("task_id"), 128),
        "turn_id": _text(kwargs.get("turn_id"), 128),
        "platform": _text(kwargs.get("platform"), 64),
        "model": _text(kwargs.get("model"), 160),
        **_billing_metadata(kwargs),
        # Served-model provenance (F130). Pricing still follows the requested
        # model: relays can report snapshot ids the catalogue does not know,
        # and no substitution mispricing is proven. The column exists so a
        # future comparison can measure substitution if it ever matters.
        "response_model": _text(kwargs.get("response_model"), 160) or None,
        "api_mode": _text(kwargs.get("api_mode"), 40),
        "aux_task": _text(kwargs.get("aux_task"), 64),
        "streaming": bool(kwargs.get("streaming") or kwargs.get("first_chunk_at")),
        "api_call_count": _int(kwargs.get("api_call_count")),
        "error_type": _safe_error_type(error_type),
        "status_code": status,
        "recorded_at": time.time(),
        "call_class": _call_class(kind, kwargs),
        "usage_reported": _usage_reported(kwargs.get("usage")),
        **usage,
        **_usage_provenance(kwargs.get("usage")),
    }


def _advisor_records(parent: dict[str, Any], kwargs: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-slot MoA advisor rows for one hook call (F129).

    Hermes folds advisor fan-out spend into its own counters but hands the
    plugin aggregator-only usage; the per-advisor breakdown arrives
    separately as ``moa_references``. Each slot with a usable route and
    non-zero tokens becomes its own row (same turn, its own provider and
    model) so catalogue pricing attributes the spend instead of dropping
    it. Advisor text (``output``) is never stored. Slots without a route
    or without tokens are skipped: they carry no measurable spend.
    """
    refs = kwargs.get("moa_references")
    if not isinstance(refs, list) or not refs:
        return []
    rows: list[dict[str, Any]] = []
    for index, ref in enumerate(refs):
        if not isinstance(ref, dict):
            continue
        model = _text(ref.get("model"), 160)
        provider = _text(ref.get("provider"), 80)
        usage = _usage_tokens(ref.get("usage"))
        if not model or not provider or not any(usage.values()):
            continue
        rows.append({
            "event_id": f"{parent['event_id']}:moa:{index}",
            "ts": parent["ts"],
            "started_at": parent.get("started_at"),
            "ended_at": parent.get("ended_at"),
            "session_id": parent.get("session_id", ""),
            "project_path": parent.get("project_path"),
            "project_kind": parent.get("project_kind"),
            "task_id": parent.get("task_id", ""),
            "turn_id": parent.get("turn_id", ""),
            "platform": parent.get("platform", ""),
            "model": model,
            "provider": provider,
            "response_model": None,
            "api_mode": "",
            "aux_task": "",
            "streaming": False,
            "outcome": "ok",
            "api_call_count": 1,
            "error_type": "",
            "status_code": None,
            "recorded_at": time.time(),
            "call_class": parent.get("call_class"),
            **usage,
            **_usage_provenance(ref.get("usage")),
        })
    return rows


_MOA_USAGE_FIELDS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens", "prompt_tokens", "total_tokens",
)
# Absorb brief concurrent SQLite writes without leaving a matched summary duplicated.
_STORE_WRITE_RETRIES = 40
_STORE_WRITE_RETRY_DELAY = 0.002
_AUXILIARY_LOOKUP_RETRIES = 3


def _read_turn_auxiliary_rows(
    parent: dict[str, Any], aux_task: str, *, moa_summaries: bool = False,
    aggregator_summaries: bool = False,
) -> list[dict[str, Any]] | None:
    scope = tuple(_text(parent.get(key), 128) for key in ("session_id", "task_id", "turn_id"))
    if not all(scope):
        return None
    target = Path(store.event_db_path())
    try:
        if target.is_symlink():
            return None
        target.stat()
    except FileNotFoundError:
        return []
    except OSError:
        return None

    try:
        conn = sqlite3.connect(target.absolute().as_uri() + "?mode=ro", uri=True, timeout=0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=0")
            fields = (
                "event_id, ts, started_at, ended_at, session_id, task_id, turn_id, platform, "
                "model, provider, response_model, api_mode, outcome, aux_task, streaming, "
                "api_call_count, call_class, error_type, status_code, recorded_at, "
                "input_tokens, output_tokens, "
                "cache_read_tokens, cache_write_tokens, reasoning_tokens, prompt_tokens, "
                "total_tokens, cache_read_reported, cache_write_reported"
            )
            if moa_summaries:
                rows = conn.execute(
                    f"SELECT {fields} FROM calls "
                    "WHERE session_id=? AND task_id=? AND turn_id=? AND aux_task='' "
                    "AND event_id GLOB '*:moa:[0-9]*' ORDER BY ts, event_id",
                    scope,
                ).fetchall()
            elif aggregator_summaries:
                rows = conn.execute(
                    f"SELECT {fields} FROM calls "
                    "WHERE session_id=? AND task_id=? AND turn_id=? AND aux_task='' "
                    "AND LOWER(provider)='moa' AND event_id NOT GLOB '*:moa:[0-9]*' "
                    "ORDER BY ts, event_id",
                    scope,
                ).fetchall()
            else:
                moa_scope = aux_task in {"moa_reference", "moa_aggregator"}
                moa_filter = " AND aux_task IN ('moa_reference', 'moa_aggregator')" if moa_scope else ""
                rows = conn.execute(
                    f"SELECT {fields} FROM calls "
                    "WHERE session_id=? AND task_id=? AND turn_id=? AND aux_task=?"
                    f"{moa_filter} ORDER BY ts, event_id",
                    (*scope, aux_task),
                ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()
    except (OSError, sqlite3.Error, ValueError):
        return None


def _within_parent_interval(row: dict[str, Any], parent: dict[str, Any]) -> bool:
    try:
        start = float(parent["started_at"])
        end = float(parent["ended_at"])
        row_start = float(row.get("started_at") if row.get("started_at") is not None else row["ts"])
        row_end = float(row.get("ended_at") if row.get("ended_at") is not None else row["ts"])
    except (KeyError, TypeError, ValueError):
        return False
    return row_start >= start - 0.05 and row_end <= end + 0.05


def _before_parent_interval(row: dict[str, Any], parent: dict[str, Any]) -> bool:
    try:
        start = float(parent["started_at"])
        row_end = float(row.get("ended_at") if row.get("ended_at") is not None else row["ts"])
    except (KeyError, TypeError, ValueError):
        return False
    return row_end < start - 0.05


def _same_route(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return (left.get("model"), left.get("provider")) == (right.get("model"), right.get("provider"))


def _same_usage(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return all(_int(left.get(key)) == _int(right.get(key)) for key in _MOA_USAGE_FIELDS)


def _reconcile_auxiliary_match(
    physical: dict[str, Any], summary: dict[str, Any], aux_task: str, hook: str,
) -> bool:
    for attempt in range(_STORE_WRITE_RETRIES):
        try:
            return store.reconcile_auxiliary_match(
                str(physical.get("event_id") or ""), summary, aux_task,
            )
        except (sqlite3.Error, OSError, store.WriteContended, ValueError, KeyError):
            log.debug("spendsense: %s auxiliary reconciliation failed", hook)
        if attempt < _STORE_WRITE_RETRIES - 1:
            time.sleep(_STORE_WRITE_RETRY_DELAY)
    return False


def _record_accounting_fallback(record: dict[str, Any], hook: str) -> None:
    for attempt in range(_STORE_WRITE_RETRIES):
        try:
            store.record(record)
            return
        except store.WriteContended:
            if attempt < _STORE_WRITE_RETRIES - 1:
                time.sleep(_STORE_WRITE_RETRY_DELAY)
        except (sqlite3.Error, OSError, ValueError, KeyError):
            log.debug("spendsense: %s accounting fallback failed", hook)
            return
    log.debug("spendsense: %s accounting fallback remained contended", hook)


def _record_moa_advisors(parent: dict[str, Any], kwargs: dict[str, Any], hook: str) -> None:
    summaries = _advisor_records(parent, kwargs)
    if not summaries:
        return
    physical_rows = _read_turn_auxiliary_rows(parent, "moa_reference")
    if physical_rows is None:
        for summary in summaries:
            _record_accounting_fallback(summary, hook)
        _reconcile_saved_auxiliary(
            parent, "moa_reference",
            {str(summary.get("event_id") or "") for summary in summaries}, hook,
        )
        return

    current = [row for row in physical_rows if _within_parent_interval(row, parent)]
    current_ids = {str(row.get("event_id") or "") for row in current}
    before = [
        row for row in physical_rows
        if str(row.get("event_id") or "") not in current_ids
        and _before_parent_interval(row, parent)
    ]
    eligible = [*current, *before]
    used: set[str] = set()
    unmatched: list[dict[str, Any]] = []

    for summary in summaries:
        candidates = [
            row for row in eligible
            if row.get("event_id") not in used and _same_route(row, summary)
        ]
        exact = [row for row in candidates
                 if row.get("outcome") == "ok" and _same_usage(row, summary)]
        matched = False
        for physical in exact:
            if _reconcile_auxiliary_match(physical, summary, "moa_reference", hook):
                used.add(str(physical.get("event_id") or ""))
                matched = True
                break
        if matched:
            continue

        unmatched.append(summary)

    # Hermes reports the configured route in moa_references but the physical
    # hook reports the route that served a fallback. Only correlate a route
    # mismatch when both sides have one unique in-scope match and no same-route
    # candidate; ambiguous attempts keep their summary rows.
    pending = list(unmatched)
    while pending:
        available = [row for row in eligible
                     if row.get("event_id") not in used and row.get("outcome") == "ok"]
        candidates_by_summary: dict[str, list[dict[str, Any]]] = {}
        summaries_by_physical: dict[str, list[dict[str, Any]]] = {}
        for summary in pending:
            summary_id = str(summary.get("event_id") or "")
            same_route_evidence = any(
                row.get("outcome") == "ok" and _same_route(row, summary)
                and _same_usage(row, summary) for row in eligible
            )
            candidates = [
                row for row in available
                if not same_route_evidence and not _same_route(row, summary)
                and _same_usage(row, summary)
            ]
            candidates_by_summary[summary_id] = candidates
            for physical in candidates:
                physical_id = str(physical.get("event_id") or "")
                summaries_by_physical.setdefault(physical_id, []).append(summary)

        unique_pairs = [
            (summary, candidates[0])
            for summary in pending
            if len(candidates := candidates_by_summary[str(summary.get("event_id") or "")]) == 1
            and len(summaries_by_physical[str(candidates[0].get("event_id") or "")]) == 1
        ]
        if not unique_pairs:
            break

        reconciled_ids: set[str] = set()
        for summary, physical in unique_pairs:
            if _reconcile_auxiliary_match(physical, summary, "moa_reference", hook):
                used.add(str(physical.get("event_id") or ""))
                reconciled_ids.add(str(summary.get("event_id") or ""))
        if not reconciled_ids:
            break
        pending = [
            summary for summary in pending
            if str(summary.get("event_id") or "") not in reconciled_ids
        ]

    for summary in pending:
        _record_accounting_fallback(summary, hook)
    if pending:
        _reconcile_saved_auxiliary(
            parent, "moa_reference",
            {str(summary.get("event_id") or "") for summary in pending}, hook,
        )


def _physical_fits_summary(physical: dict[str, Any], summary: dict[str, Any], task: str) -> bool:
    if task == "moa_reference":
        return (_within_parent_interval(physical, summary)
                or _before_parent_interval(physical, summary))
    return _within_parent_interval(physical, summary)


def _reconcile_pending_auxiliary(
    physical: dict[str, Any], hook: str, *, summary_event_ids: set[str] | None = None,
) -> None:
    task = str(physical.get("aux_task") or "")
    if (task not in {"moa_reference", "moa_aggregator"}
            or physical.get("outcome") != "ok" or _int(physical.get("total_tokens")) <= 0):
        return

    summaries = None
    lookup_retries = _AUXILIARY_LOOKUP_RETRIES if summary_event_ids is not None else 1
    for attempt in range(lookup_retries):
        summaries = _read_turn_auxiliary_rows(
            physical,
            task,
            moa_summaries=task == "moa_reference",
            aggregator_summaries=task == "moa_aggregator",
        )
        if summaries is not None:
            break
        if attempt < lookup_retries - 1:
            time.sleep(_STORE_WRITE_RETRY_DELAY)
    if summaries is None:
        return
    if summary_event_ids is not None:
        summaries = [
            summary for summary in summaries
            if str(summary.get("event_id") or "") in summary_event_ids
        ]
    candidates = []
    for summary in summaries:
        if not _physical_fits_summary(physical, summary, task):
            continue
        if (summary.get("outcome") == "ok" and _int(summary.get("total_tokens")) > 0
                and _same_usage(physical, summary)):
            candidates.append(summary)
        elif (task == "moa_aggregator" and summary.get("outcome") == "missing_usage"
                and not any(_int(summary.get(key)) for key in _MOA_USAGE_FIELDS)):
            # With no counters, only a unique successful physical call
            # within the parent interval can own the summary's evidence.
            siblings = _read_turn_auxiliary_rows(summary, task)
            if siblings is None or sum(
                    row["outcome"] == "ok" and _within_parent_interval(row, summary)
                    for row in siblings) != 1:
                continue
            candidates.append({
                **summary,
                **{key: _int(physical.get(key)) for key in _MOA_USAGE_FIELDS},
                "outcome": "ok",
            })
    if not candidates:
        return

    if task == "moa_aggregator":
        for summary in candidates:
            if _reconcile_auxiliary_match(physical, summary, task, hook):
                return
        return

    for summary in candidates:
        if _same_route(physical, summary) and _reconcile_auxiliary_match(
                physical, summary, task, hook):
            return

    physical_rows = _read_turn_auxiliary_rows(physical, task)
    if physical_rows is None:
        return
    available_physical = [
        row for row in physical_rows
        if row.get("outcome") == "ok" and _int(row.get("total_tokens")) > 0
    ]
    route_mismatches = []
    for summary in candidates:
        if _same_route(physical, summary):
            continue
        same_route_evidence = any(
            _same_route(row, summary) and _same_usage(row, summary)
            and _physical_fits_summary(row, summary, task)
            for row in available_physical
        )
        if same_route_evidence:
            continue
        possible_physical = [
            row for row in available_physical
            if not _same_route(row, summary) and _same_usage(row, summary)
            and _physical_fits_summary(row, summary, task)
        ]
        possible_summaries = [
            other for other in candidates
            if not _same_route(physical, other) and _same_usage(physical, other)
        ]
        if (len(possible_physical) == 1
                and str(possible_physical[0].get("event_id") or "")
                == str(physical.get("event_id") or "")
                and len(possible_summaries) == 1
                and str(possible_summaries[0].get("event_id") or "")
                == str(summary.get("event_id") or "")):
            route_mismatches.append(summary)
    if len(route_mismatches) == 1:
        _reconcile_auxiliary_match(physical, route_mismatches[0], task, hook)


def _reconcile_saved_auxiliary(
    parent: dict[str, Any], task: str, summary_event_ids: set[str], hook: str,
) -> None:
    if not summary_event_ids:
        return
    physical_rows = None
    for attempt in range(_AUXILIARY_LOOKUP_RETRIES):
        physical_rows = _read_turn_auxiliary_rows(parent, task)
        if physical_rows is not None:
            break
        if attempt < _AUXILIARY_LOOKUP_RETRIES - 1:
            time.sleep(_STORE_WRITE_RETRY_DELAY)
    if physical_rows is None:
        return

    for physical in physical_rows:
        if not _physical_fits_summary(physical, parent, task):
            continue
        _reconcile_pending_auxiliary(
            physical, hook, summary_event_ids=summary_event_ids,
        )


def _post_api_request(**kwargs: Any) -> None:
    try:
        record = _base_record("main", kwargs)
        record["outcome"] = "ok" if record["total_tokens"] > 0 else "missing_usage"
        current_aggregators = []
        saved_aggregator_summary = False
        if record["provider"].strip().lower() == "moa":
            aggregator_rows = _read_turn_auxiliary_rows(record, "moa_aggregator")
            if aggregator_rows is not None:
                current_aggregators = [
                    row for row in aggregator_rows
                    if _within_parent_interval(row, record)
                    and row.get("outcome") in {"ok", "missing_usage"}
                ]
        if current_aggregators:
            exact = [
                row for row in current_aggregators
                if row.get("outcome") == "ok" and record["total_tokens"] > 0
                and _same_usage(row, record)
            ]
            matched = False
            for physical in exact:
                if _reconcile_auxiliary_match(
                        physical, record, "moa_aggregator", "post_api_request"):
                    matched = True
                    break
            if not matched and (record["total_tokens"] > 0 or record.get("debit_usd") is not None
                                or record.get("funding") is not None):
                _record_accounting_fallback(record, "post_api_request")
                saved_aggregator_summary = True
        else:
            if record["provider"].strip().lower() == "moa":
                _record_accounting_fallback(record, "post_api_request")
                saved_aggregator_summary = True
            else:
                store.record(record)
        if saved_aggregator_summary:
            _reconcile_saved_auxiliary(
                record, "moa_aggregator", {str(record.get("event_id") or "")},
                "post_api_request",
            )
        _record_moa_advisors(record, kwargs, "post_api_request")
    except Exception:
        log.debug("spendsense: post_api_request record failed")


def _post_auxiliary_call(**kwargs: Any) -> None:
    try:
        record = _base_record("aux", kwargs)
        if kwargs.get("error"):
            record["outcome"] = "error"
        elif record["total_tokens"] > 0:
            record["outcome"] = "ok"
        else:
            record["outcome"] = "missing_usage"
        _record_accounting_fallback(record, "post_auxiliary_call")
        _reconcile_pending_auxiliary(record, "post_auxiliary_call")
    except Exception:
        log.debug("spendsense: post_auxiliary_call record failed")


def _api_request_error(**kwargs: Any) -> None:
    try:
        record = _base_record("main", kwargs)
        record["outcome"] = "error"
        # Preserve any usage the provider reported for the failed attempt; the
        # report counts it as unpriced rather than pretending it was free.
        store.record(record)
    except Exception:
        log.debug("spendsense: api_request_error record failed")


_HANDLERS = {
    "post_api_request": _post_api_request,
    "post_auxiliary_call": _post_auxiliary_call,
    "api_request_error": _api_request_error,
}

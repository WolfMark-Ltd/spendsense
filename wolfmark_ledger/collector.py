"""Observer-only per-call collector.

Registers three Hermes observer hooks and writes minimal accounting metadata to
the plugin-owned SQLite store. Every callback is fail-open: an error is logged
at debug level and the agent continues.

No prompt, response, request body, header or credential is read or stored.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import time
import uuid
from contextvars import ContextVar
from typing import Any

try:
    from . import store
except ImportError:  # isolated capability probe loads collector as top-level
    import store  # type: ignore

log = logging.getLogger(__name__)

_HOOKS = ("post_api_request", "post_auxiliary_call", "api_request_error")
_AUXILIARY_HOOK_REGISTERED = False
_PENDING_MOA_AGGREGATOR: ContextVar[dict[str, Any] | None] = ContextVar(
    "spend_sense_pending_moa_aggregator", default=None
)


def install(ctx: Any) -> None:
    """Register the hooks. Missing support or a storage error never blocks Hermes."""
    global _AUXILIARY_HOOK_REGISTERED
    _AUXILIARY_HOOK_REGISTERED = False
    register = getattr(ctx, "register_hook", None)
    if not callable(register):
        log.debug("spend-sense: ctx.register_hook unavailable; collector disabled")
        return
    # Capture the cumulative baseline before hooks can record events, so
    # reconciliation compares like with like. One small read; failure is
    # non-fatal.
    try:
        store.bootstrap()
    except Exception:
        log.debug("spend-sense: baseline bootstrap failed")
    else:
        try:
            store.prune_existing(max_seconds=1.0)
        except Exception:
            log.debug("spend-sense: startup retention maintenance failed")
    for name in _HOOKS:
        try:
            register(name, _HANDLERS[name])
        except Exception:
            log.warning("spend-sense: could not register %s; continuing", name)
        else:
            if name == "post_auxiliary_call":
                _AUXILIARY_HOOK_REGISTERED = True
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
            log.debug("spend-sense: idle retention maintenance could not be registered")


def _run_idle_retention(_run: Any) -> str:
    try:
        deleted = store.prune_existing(max_seconds=3.0)
    except Exception:
        log.warning("spend-sense: idle retention maintenance failed")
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
        "provider": _text(kwargs.get("provider"), 80),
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


def _record_advisors(parent: dict[str, Any], kwargs: dict[str, Any], hook: str) -> None:
    for row in _advisor_records(parent, kwargs):
        try:
            store.record(row)
        except Exception:
            log.debug("spend-sense: %s advisor record failed", hook)


def _merge_moa_aggregator_usage(
    aggregator: dict[str, Any], kwargs: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(aggregator)
    usage = _usage_tokens(kwargs.get("usage"))
    merged.update(usage)
    merged.update(_usage_provenance(kwargs.get("usage")))
    merged["outcome"] = "ok"
    merged["error_type"] = ""
    merged["status_code"] = None
    merged["recorded_at"] = time.time()
    return merged


def _post_api_request(**kwargs: Any) -> None:
    try:
        provider = _text(kwargs.get("provider"), 80).strip().lower()
        pending_aggregator = _PENDING_MOA_AGGREGATOR.get()
        _PENDING_MOA_AGGREGATOR.set(None)
        if provider == "moa" and _AUXILIARY_HOOK_REGISTERED and pending_aggregator:
            if (not pending_aggregator.get("total_tokens")
                    and _usage_tokens(kwargs.get("usage"))["total_tokens"] > 0):
                pending_aggregator = _merge_moa_aggregator_usage(pending_aggregator, kwargs)
            store.record(pending_aggregator)
            return

        record = _base_record("main", kwargs)
        record["outcome"] = "ok" if record["total_tokens"] > 0 else "missing_usage"
        store.record(record)
        if not _AUXILIARY_HOOK_REGISTERED:
            _record_advisors(record, kwargs, "post_api_request")
    except Exception:
        log.debug("spend-sense: post_api_request record failed")


def _post_auxiliary_call(**kwargs: Any) -> None:
    try:
        record = _base_record("aux", kwargs)
        if kwargs.get("error"):
            record["outcome"] = "error"
        elif record["total_tokens"] > 0:
            record["outcome"] = "ok"
        else:
            record["outcome"] = "missing_usage"
        store.record(record)
        if (_AUXILIARY_HOOK_REGISTERED
                and _text(kwargs.get("aux_task"), 64) == "moa_aggregator"):
            _PENDING_MOA_AGGREGATOR.set(record)
        if not _AUXILIARY_HOOK_REGISTERED:
            _record_advisors(record, kwargs, "post_auxiliary_call")
    except Exception:
        log.debug("spend-sense: post_auxiliary_call record failed")


def _api_request_error(**kwargs: Any) -> None:
    try:
        _PENDING_MOA_AGGREGATOR.set(None)
        record = _base_record("main", kwargs)
        record["outcome"] = "error"
        # Preserve any usage the provider reported for the failed attempt; the
        # report counts it as unpriced rather than pretending it was free.
        store.record(record)
    except Exception:
        log.debug("spend-sense: api_request_error record failed")


_HANDLERS = {
    "post_api_request": _post_api_request,
    "post_auxiliary_call": _post_auxiliary_call,
    "api_request_error": _api_request_error,
}

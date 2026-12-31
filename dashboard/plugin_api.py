"""SpendSense backend API.

Mounted by Hermes at ``/api/plugins/spendsense/`` through the
supported dashboard plugin mechanism (``dashboard/manifest.json`` -> ``api``).
The dashboard's own authentication gate covers these routes; this module adds
no second credential.

Analytics reads Hermes state and the call store read-only. Membership and billing
endpoints can write plugin-owned user data; the collector writes the call store.
Model News is local-first: the snapshot diff never touches the network. Only the
opt-in "SpendSense Live Updates" setting allows one unauthenticated HTTPS GET
each of the public news and membership-plan feeds, with no user data sent;
see ``wolfmark_ledger.news`` and ``wolfmark_ledger.membership_live``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query

# The plugin root is not on sys.path when Hermes imports this file by path.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from wolfmark_ledger import LedgerUnavailable, build_ledger_report, default_db_path, load_catalogue  # noqa: E402
from wolfmark_ledger.pricing import resolve_rate  # noqa: E402
from wolfmark_ledger.atomic_file import AtomicWriteUncertain  # noqa: E402
from wolfmark_ledger import store  # noqa: E402
from wolfmark_ledger.analytics import build_analytics_report, build_session_summary  # noqa: E402
from wolfmark_ledger import allowance_weather  # noqa: E402
from wolfmark_ledger import billing  # noqa: E402
from wolfmark_ledger import digest  # noqa: E402
from wolfmark_ledger import economics  # noqa: E402
from wolfmark_ledger import budgets, forecast  # noqa: E402
from wolfmark_ledger import user_data  # noqa: E402
from wolfmark_ledger import membership_api as members  # noqa: E402
from wolfmark_ledger import membership_live as plans_live  # noqa: E402
from wolfmark_ledger.singleflight import REPORT_FLIGHT, analytics_key, budgets_key, economics_key, session_key  # noqa: E402
from wolfmark_ledger import monitoring, news as news_mod  # noqa: E402
from wolfmark_ledger.membership import CatalogueError  # noqa: E402
from wolfmark_ledger.filelock import LockUnavailable  # noqa: E402
from wolfmark_ledger.membership_store import (EntitlementStoreDurabilityError, MembershipConflict,
                                              SeatStoreDurabilityError, StoreUnreadable)  # noqa: E402

log = logging.getLogger(__name__)

router = APIRouter()

VERSION = "0.7.16"

#: Pairing level between the two halves of one release. A ``VERSION`` string
#: alone does not establish build compatibility; this integer is what a Desktop
#: bundle can act on. Bump it in the same commit as any backend change the UI
#: relies on, and raise
#: ``REQUIRED_BACKEND_CONTRACT`` in ``desktop/plugin.js`` to match.
API_CONTRACT = 6

_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")


def _read_optional_text(path: Path) -> str:
    """Text of *path*, or ``''``. Health must stay total, so every read is optional."""
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def _git_dir(root: Path) -> Path | None:
    """The Git metadata directory for *root*, following a ``gitdir:`` indirection.

    A linked worktree (``git worktree add``) and a submodule replace ``.git`` with
    a file naming the real metadata directory, relative to the tree holding the
    file. Reading ``.git/HEAD`` in that layout raises, so it has to be resolved
    first.
    """
    dot = root / ".git"
    try:
        if dot.is_dir():
            return dot
    except OSError:
        return None
    text = _read_optional_text(dot).strip()
    if not text.startswith("gitdir:"):
        return None
    target = Path(text[len("gitdir:"):].strip())
    if not target.is_absolute():
        target = root / target
    try:
        return target.resolve() if target.is_dir() else None
    except OSError:
        return None


def _git_refs_base(git_dir: Path) -> Path:
    """Where refs and ``packed-refs`` live: the common dir for a linked worktree."""
    common = _read_optional_text(git_dir / "commondir").strip()
    if not common:
        return git_dir
    path = Path(common)
    if not path.is_absolute():
        path = git_dir / path
    try:
        return path.resolve() if path.is_dir() else git_dir
    except OSError:
        return git_dir


def _git_head_revision(root: Path) -> str | None:
    """The checked-out commit, read from Git's own files rather than a subprocess.

    ``hermes plugins install`` leaves a detached checkout, so ``HEAD`` usually
    holds the SHA itself. A branch checkout names a ref, which may be a loose file
    or a line in ``packed-refs``.
    """
    git_dir = _git_dir(root)
    if git_dir is None:
        return None
    head = _read_optional_text(git_dir / "HEAD").strip()
    if not head:
        return None
    if head.startswith("ref:"):
        ref = head[4:].strip()
        refs = _git_refs_base(git_dir)
        revision = _read_optional_text(refs / ref).strip()
        if not revision:
            for line in _read_optional_text(refs / "packed-refs").splitlines():
                parts = line.strip().split()
                if len(parts) == 2 and parts[1] == ref:
                    revision = parts[0]
                    break
    else:
        revision = head
    return revision if _REVISION_RE.match(revision) else None


def _installer_revision(root: Path) -> str | None:
    """The revision an installer recorded, for a tree that carries no ``.git``."""
    try:
        catalog = json.loads((root / ".hermes-catalog.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        catalog = None
    if isinstance(catalog, dict):
        recorded = catalog.get("sha")
        if isinstance(recorded, str) and _REVISION_RE.match(recorded):
            return recorded
    try:
        registry = json.loads((root.parent / ".install-metadata.json").read_text(encoding="utf-8-sig"))
        recorded = (registry.get(root.name) or {}).get("revision")
    except (OSError, ValueError, AttributeError):
        return None
    return recorded if isinstance(recorded, str) and _REVISION_RE.match(recorded) else None


def _desktop_bundle_sha256(root: Path) -> str | None:
    """SHA-256 of the Desktop half this release ships.

    The Desktop app cannot hash its own bundle, so a pair is only provable across
    hosts if one half publishes the other's digest. This is the digest of
    ``desktop/plugin.js`` in *this* tree: the bundle the same commit released.
    """
    try:
        return hashlib.sha256((root / "desktop" / "plugin.js").read_bytes()).hexdigest()
    except OSError:
        return None


def _build_identity() -> dict[str, Any]:
    """Identity of the installed pair, for ``/health``. Never raises."""
    return {
        "contract": API_CONTRACT,
        "revision": _git_head_revision(_ROOT) or _installer_revision(_ROOT),
        "desktop_sha256": _desktop_bundle_sha256(_ROOT),
    }


#: The identity of the code this module was imported from, resolved once.
#: ``/health`` must describe the *running* build: a tree replaced in place before
#: the backend restarts is a different release, and reporting its revision against
#: the old process's ``API_CONTRACT`` would make an unfinished upgrade look
#: verified. After the restart this is recomputed from the new tree.
_BUILD_IDENTITY = _build_identity()


def _exists_for_health(path: Path) -> bool:
    """Presence check that keeps health's never-raises contract."""
    try:
        return path.exists()
    except OSError:
        return False


def _host_identity() -> str:
    """Stable id of this machine, when the OS publishes one.

    Two backends can resolve the same path strings on different machines.
    The id is empty where the OS has none; file identity still separates
    two files on one machine. Never raises.
    """
    for candidate in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
        try:
            text = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text and "\n" not in text and len(text) <= 128:
            return text
    return ""


def _file_identity(path: Path) -> str:
    """Device and inode. Ordinary writes keep both; replacing the file does not."""
    try:
        st = path.stat()
    except OSError:
        return "absent"
    return f"{st.st_dev}:{st.st_ino}"


def _baseline_anchor(path: Path) -> str:
    """The usage baseline row, written once and left alone by later inserts.

    ``absent`` and ``none`` are real answers. ``unread`` means the file was
    there but could not be read, which the fingerprint treats as unknown
    rather than as a different store.
    """
    if not path.is_file():
        return "absent"
    conn = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0)
        row = conn.execute(
            "SELECT captured_at, total_tokens, main_tokens, aux_tokens "
            "FROM baseline WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        return "unread"
    finally:
        if conn is not None:
            conn.close()
    if row is None:
        return "none"
    return "|".join("" if part is None else str(part) for part in row)


def _store_fingerprint() -> str | None:
    """Identity of this backend's store. Stable across ordinary writes.

    Resolved paths are not enough: another backend can use the same path
    strings, and replacing a file does not move its path. The id also
    includes the host, each file's device and inode, the usage store's
    erase generation, and the baseline row when it can be read. Membership
    files are renamed on every save, so only their path is included.
    An unreadable baseline yields no id, so a lock is not a new store.
    Never raises.
    """
    try:
        from wolfmark_ledger import membership_store

        state = Path(default_db_path())
        usage = Path(store.event_db_path())
        members = Path(membership_store.store_path())
        anchor = _baseline_anchor(usage)
        if anchor == "unread":
            return None
        parts = (
            str(state.resolve()),
            str(usage.resolve()),
            str(members.resolve()),
            f"host={_host_identity()}",
            f"gen={store._read_generation(usage)}",
            f"state={_file_identity(state)}",
            f"usage={_file_identity(usage)}",
            f"baseline={anchor}",
        )
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()
    except Exception:
        return None


@router.get("/health")
def health() -> dict[str, Any]:
    """Cheap liveness/readiness probe. Never raises.

    ``build`` carries the identity a Desktop bundle needs to tell whether it is
    paired with a backend from the same release: the contract level, the
    revision this module was imported from, and the digest of the Desktop half
    that release shipped. All three are optional and never raise.
    ``store_id`` is the store fingerprint contract 5 requires. Desktop uses it
    to decide whether a retained read still belongs to this backend.
    """
    db = default_db_path()
    event_db = store.event_db_path()
    catalogue = load_catalogue()
    db_present = _exists_for_health(db)
    event_db_present = _exists_for_health(event_db)
    return {
        "ok": db_present or event_db_present,
        "version": VERSION,
        "build": dict(_BUILD_IDENTITY),
        "db_present": db_present,
        "event_db_present": event_db_present,
        "event_db_status": _event_db_status(event_db),
        "rate_card": catalogue.meta(),
        "store_id": _store_fingerprint(),
    }


def _event_db_status(event_db: Path) -> str:
    """Usability of the usage store: missing, ready, or unreadable.

    Presence alone cannot distinguish an empty-but-valid store from a
    corrupt one, so reporting endpoints need this to explain zero usage
    honestly. Read-only: the probe opens, validates and closes.
    """
    try:
        event_db.stat()
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unreadable"
    try:
        conn = store.connect_reader(event_db)
    except LedgerUnavailable:
        return "unreadable"
    except Exception:  # noqa: BLE001 - health must never raise
        log.error("spendsense: usage store probe failed: " + " | ".join(traceback.format_exc().splitlines()))
        return "unreadable"
    if conn is None:  # pragma: no cover - raced deletion between exists() and open
        return "missing"
    try:
        return "ready"
    finally:
        conn.close()


@router.get("/analytics")
def analytics(
    days: int = Query(30, ge=1, le=365, description="Local-calendar window in days"),
    model: str | None = Query(None, description="Exact recorded model"),
    provider: str | None = Query(None, description="Exact recorded billing route"),
    surface: str | None = Query(None, description="Exact recorded surface"),
    task: str | None = Query(None, description="Exact recorded task; main for main-loop calls"),
    parent: str | None = Query(None, description="Operation root session id: parent plus delegated descendants"),
    scope: str | None = Query(None, pattern="^(direct|subagent|auxiliary|unattributed)$",
                              description="Delegation scope, derived read-only from state.db"),
    pricing: str = Query("strict", pattern="^(strict|third_party|approximate)$",
                         description="strict = serving route only; third_party = OpenRouter exact; approximate = cross-provider estimate"),
    presentation: str = Query("both", pattern="^(both|spend|api|accounting)$",
                              description="Which financial measures the dashboard leads with"),
) -> dict[str, Any]:
    """Aggregated timestamped calls only; filters are exact and combined with AND."""
    try:
        route_arrangements = members.route_arrangements_payload()
        route_kinds = members.route_kinds_payload()
        now = time.time()
        key = analytics_key(days=days, model=model, provider=provider,
                            surface=surface, task=task, parent=parent or None,
                            scope=scope or None, pricing_mode=pricing,
                            presentation=presentation,
                            arrangements=route_arrangements or None,
                            kinds=route_kinds or None, now=now)
        return REPORT_FLIGHT.run(key, lambda: build_analytics_report(
            days=days, model=model, provider=provider, surface=surface,
            task=task, parent=parent or None, scope=scope or None, now=now,
            pricing_mode=pricing, presentation=presentation,
            route_arrangements=route_arrangements or None,
            route_kinds=route_kinds or None))
    except LedgerUnavailable as exc:
        raise HTTPException(status_code=503, detail="analytics call store unavailable") from exc
    except Exception as exc:  # noqa: BLE001 - report errors must not expose internal details
        log.error("spendsense: analytics report failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="analytics report failed") from exc


def _parse_project_selection(selected: str | None) -> set[str] | None:
    if selected is None:
        return None
    ids = set(selected.split(","))
    if not ids or any(not re.fullmatch(r"[0-9a-f]{64}|unattributed", item) for item in ids):
        raise HTTPException(status_code=422, detail="invalid project selection")
    return ids


@router.get("/projects")
def projects(days: int = Query(30, ge=1, le=365),
             selected: str | None = Query(None, max_length=7000)) -> dict[str, Any]:
    """Project-associated timestamped calls, using the shared analytics rules."""
    ids = _parse_project_selection(selected)
    try:
        arrangements = members.route_arrangements_payload()
        kinds = members.route_kinds_payload()
        return build_analytics_report(days=days, project_data=True, project_ids=ids,
            include_previous=False, route_arrangements=arrangements or None,
            route_kinds=kinds or None)
    except LedgerUnavailable as exc:
        raise HTTPException(status_code=503, detail="analytics call store unavailable") from exc
    except Exception as exc:
        log.error("spendsense: project report failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="project report failed") from exc


@router.get("/session/summary")
def session_summary(
    session_id: str = Query(..., min_length=1, max_length=200,
                            description="Hermes session id recorded on each call row"),
    population: str = Query("all", pattern="^(main|auxiliary|all)$",
                            description="main = provable main-loop calls only; all = every recorded call"),
    provider: str | None = Query(None, description="Exact recorded billing route"),
    model: str | None = Query(None, description="Exact recorded model"),
    pricing: str = Query("strict", pattern="^(strict|third_party|approximate)$"),
) -> dict[str, Any]:
    """One session's canonical figures with an explicit population scope.

    A narrower scope is refused, never widened, when the rows predate the
    ``call_class`` column: an older store cannot prove which calls were
    main-loop work.
    """
    try:
        route_arrangements = members.route_arrangements_payload()
        route_kinds = members.route_kinds_payload()
        now = time.time()
        key = session_key(session_id=session_id, population=population,
                          provider=provider or None, model=model or None,
                          pricing=pricing,
                          arrangements=route_arrangements or None, kinds=route_kinds or None)
        return REPORT_FLIGHT.run(key, lambda: build_session_summary(
            session_id=session_id, population=population,
            provider=provider or None, model=model or None, now=now,
            pricing_mode=pricing,
            route_arrangements=route_arrangements or None, route_kinds=route_kinds or None))
    except LedgerUnavailable as exc:
        raise HTTPException(status_code=503, detail="session call store unavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - report errors must not expose internal details
        log.error("spendsense: session summary failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="session summary failed") from exc


@router.get("/ledger")
def ledger(
    days: int = Query(30, ge=1, le=365, description="Rolling window in days"),
    basis: str = Query("hybrid", pattern="^(billed|list|hybrid)$",
                       description="billed = recorded charges; list = API-equivalent; hybrid = both"),
) -> dict[str, Any]:
    """Timestamped period report plus the separate cumulative baseline.

    ``totals`` and ``by_*`` cover only calls recorded since installation. The
    all-time ``baseline`` is never added to them; ``reconciliation`` shows how
    captured tokens compare with state.db growth.
    """
    try:
        return build_ledger_report(days=days, basis=basis)
    except LedgerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - a read-only report must fail closed
        log.error("spendsense: report failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="ledger report failed") from exc


@router.get("/rates")
def rates(provider: str | None = Query(None), model: str | None = Query(None),
          at: float | None = Query(None, description="Unix time; selects peak/off-peak window")) -> dict[str, Any]:
    """Resolved rate plus catalogue freshness. Read-only; no network."""
    import time as _time
    book = load_catalogue()
    meta = book.meta()
    age = None
    if book.as_of:
        try:
            from datetime import datetime
            age = max(0, int(_time.time() - datetime.fromisoformat(book.as_of).timestamp()))
        except (TypeError, ValueError):
            age = None
    payload: dict[str, Any] = {
        "ok": True,
        "catalogue": {**meta, "as_of": book.as_of, "age_seconds": age,
                      "stale": bool(age is not None and age > 24 * 3600),
                      "verified_at": max((v[1] for v in book.official.values()), default="")},
        "fallback": {"bundled": True, "note": "Desktop uses its bundled snapshot if this endpoint is unavailable"},
    }
    if provider and model:
        at_ts = at if isinstance(at, (int, float)) else _time.time()
        hit, native = resolve_rate(book, provider, model, at=at_ts)
        payload["rate"] = None if not hit else {
            "provider": hit.provider, "model": hit.model, "route_provider": hit.route_provider,
            "input": hit.rate.input, "output": hit.rate.output,
            "cache_read": hit.rate.cache_read, "cache_write": hit.rate.cache_write,
            "cache_write_rates": [{"retention": name, "rate": value}
                                  for name, value in hit.rate.cache_write_rates],
            "has_tiers": bool(hit.rate.tiers),
            "flat": not hit.rate.tiers,
            "tiers": [{"threshold": tier.threshold, "inclusive": bool(tier.inclusive),
                       "input": tier.input,
                       "output": tier.output, "cache_read": tier.cache_read,
                       "cache_write": tier.cache_write,
                       "cache_write_rates": [{"retention": name, "rate": value}
                                             for name, value in tier.cache_write_rates]}
                      for tier in hit.rate.tiers],
            "tier_semantics": "whole_request" if hit.rate.tiers else None,
            "provenance": hit.provenance, "source": hit.source,
            "provisional": list(getattr(hit, "provisional", ())),
        }
        if native is not None:
            # The provider's own billed rates, kept apart from the list basis
            # above: an estimated effective cost, never a reported charge.
            payload["effective_rate"] = {
                "input": native.input, "output": native.output,
                "cache_read": native.cache_read, "basis": "effective",
                "cache_write": native.cache_write,
                "list_input": native.list_input, "list_output": native.list_output,
                "list_cache_read": native.list_cache_read,
                "list_cache_write": native.list_cache_write,
                "as_of": native.as_of,
            }
    return payload


@router.get("/news")
def news(scope: str = "foryou", category: str = "all") -> dict[str, Any]:
    """Stored local news plus the cached central feed. Read-only; no network."""
    try:
        payload = news_mod.news_payload()
        return monitoring.personalise_payload(
            payload, scope=scope, category=category)
    except Exception as exc:  # noqa: BLE001 - report errors must not expose internal details
        log.error("spendsense: news payload failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="news unavailable") from exc


@router.post("/news/refresh")
def news_refresh(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """User-triggered refresh: local snapshot diff, then the central fetch if due.

    The local diff never touches the network. The central feed is fetched only
    when "SpendSense Live Updates" is enabled and the cache is stale; any
    fetch failure keeps the previous cache and is reported in the payload.
    The local diff is throttled to one check per interval unless the body
    passes ``{"force": true}`` for an explicit user refresh.
    """
    options = body or {}
    try:
        payload = news_mod.refresh_payload(
            throttle=bool(options.get("throttled", True)),
            force=bool(options.get("force", False)))
        return monitoring.personalise_payload(payload)
    except Exception as exc:  # noqa: BLE001 - report errors must not expose internal details
        log.error("spendsense: news refresh failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="news refresh failed") from exc


@router.put("/news/settings")
def news_settings(body: dict[str, Any]) -> dict[str, Any]:
    """Opt the profile into or out of SpendSense Live Updates (default off)."""
    try:
        result = news_mod.save_settings(body.get("live_updates"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AtomicWriteUncertain as exc:
        raise HTTPException(status_code=503, detail="news_write_uncertain: reload news settings before retrying") from exc
    return {"ok": True, **result}


@router.get("/membership/plans")
def membership_plans() -> dict[str, Any]:
    try:
        pending = plans_live.queue_due_refresh()
        payload = members.plans_payload()
        payload["central"]["refresh_pending"] = pending
        return payload
    except CatalogueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/membership/plans/refresh")
def membership_plans_refresh() -> dict[str, Any]:
    """User-triggered plans refresh: central catalogue fetch if due.

    The central plans feed is fetched only when "SpendSense Live
    Updates" is enabled and the cache is stale; any fetch failure keeps
    the previous cache and is reported in the payload. Stored
    memberships, fees and selections are never altered.
    """
    try:
        return members.refresh_plans_payload()
    except CatalogueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - report errors must not expose internal details
        log.error("spendsense: plans refresh failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="plans refresh failed") from exc


def _store_unreadable(exc: StoreUnreadable | LockUnavailable) -> HTTPException:
    """503 with a machine-readable prefix; the pane turns it into a storage notice."""
    prefix = "store_busy" if isinstance(exc, LockUnavailable) else "store_unreadable"
    return HTTPException(status_code=503, detail=f"{prefix}: {exc}")


@router.get("/membership/accounts")
def membership_accounts(native: bool = Query(False, description="Read account usage through Hermes")):
    """Stored memberships with plan, effective fee and merge-free quota rows.

    ``native=true`` asks Hermes for its own account reading. It is off by
    default so a plain render never triggers a provider call.
    """
    try:
        return members.accounts_payload(native=native)
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except CatalogueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/membership/discover")
def membership_discover(native: bool = Query(False, description="Also read account usage through Hermes")):
    """Find configured accounts and merge them into the store."""
    try:
        return members.discover_payload(include_native=native)
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except CatalogueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except MembershipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except EntitlementStoreDurabilityError as exc:
        raise HTTPException(status_code=503, detail="entitlement_write_uncertain: reload membership data before retrying") from exc
    except SeatStoreDurabilityError as exc:
        raise HTTPException(status_code=503, detail="seat_write_uncertain: reload membership data before retrying") from exc
    except AtomicWriteUncertain as exc:
        raise HTTPException(status_code=503, detail="membership_write_uncertain: reload membership data before retrying") from exc
    except Exception as exc:  # noqa: BLE001 - discovery must fail closed, never 500 with internals
        log.error("spendsense: discovery failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="discovery failed") from exc


@router.put("/membership/accounts/{account_id}")
def membership_save(account_id: str, account: dict[str, Any],
                    if_rev: str | None = Query(None)) -> dict[str, Any]:
    """Save an existing membership using its revision token."""
    try:
        return members.save_payload(account_id, account, if_rev=if_rev)
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except KeyError as exc:
        # Unknown here means "not in this store", which is what a stale card from
        # another gateway looks like. Never create it implicitly.
        raise HTTPException(status_code=404, detail="no such membership in this store") from exc
    except MembershipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SeatStoreDurabilityError as exc:
        raise HTTPException(status_code=503, detail="seat_write_uncertain: reload membership data before retrying") from exc
    except AtomicWriteUncertain as exc:
        raise HTTPException(status_code=503, detail="membership_write_uncertain: reload membership data before retrying") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/membership/accounts/{account_id}/arrangement")
def membership_arrangement_save(account_id: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        return members.save_arrangement_payload(account_id, body)
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such membership in this store") from exc
    except MembershipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except EntitlementStoreDurabilityError as exc:
        raise HTTPException(status_code=503, detail="entitlement_write_uncertain: reload membership data before retrying") from exc
    except AtomicWriteUncertain as exc:
        raise HTTPException(status_code=503, detail="membership_write_uncertain: reload membership data before retrying") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/membership/accounts/{account_id}")
def membership_delete(account_id: str) -> dict[str, Any]:
    """Delete a membership and its associated seat history."""
    try:
        return members.delete_payload(account_id)
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except SeatStoreDurabilityError as exc:
        raise HTTPException(status_code=503, detail="seat_write_uncertain: reload membership data before retrying") from exc
    except AtomicWriteUncertain as exc:
        raise HTTPException(status_code=503, detail="membership_write_uncertain: reload membership data before retrying") from exc


@router.put("/membership/accounts/{account_id}/seats")
def membership_seats_save(account_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """Append a seat revision after checking account and seat revisions."""
    try:
        return members.save_seat_payload(account_id, body)
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such membership") from exc
    except MembershipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SeatStoreDurabilityError as exc:
        raise HTTPException(status_code=503, detail="seat_write_uncertain: reload membership data before retrying") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/membership/accounts/{account_id}/exhaustion")
def membership_declare(account_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """Record a manual exhaustion mark. Never presented as provider-confirmed."""
    try:
        return members.declare_payload(account_id, body)
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such membership") from exc
    except MembershipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AtomicWriteUncertain as exc:
        raise HTTPException(status_code=503, detail="membership_write_uncertain: reload membership data before retrying") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/membership/accounts/{account_id}/exhaustion/{entry_id}")
def membership_clear(account_id: str, entry_id: str) -> dict[str, Any]:
    try:
        return members.clear_payload(account_id, entry_id)
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such mark") from exc
    except MembershipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AtomicWriteUncertain as exc:
        raise HTTPException(status_code=503, detail="membership_write_uncertain: reload membership data before retrying") from exc


@router.get("/economics/summary")
def economics_summary(
    days: int = Query(30, ge=1, le=365, description="Trailing usage window in days"),
    trend_months: int = Query(6, ge=0, le=6, description="Calendar months of fee-vs-usage trend"),
) -> dict[str, Any]:
    """Subscription fees vs attributed API-equivalent usage.

    Read-only: fees resolve from the membership store and plans catalogue,
    usage from the timestamped call store. Currencies are never combined
    without an explicit user-supplied FX rate.
    """
    try:
        now = time.time()
        key = economics_key(days=days, trend_months=trend_months,
                            arrangements=None, now=now)
        return REPORT_FLIGHT.run(
            key, lambda: economics.build_economics_report(
                days=days, trend_months=trend_months, now=now, current_record=True))
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except CatalogueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LedgerUnavailable as exc:
        raise HTTPException(status_code=503, detail="economics call store unavailable") from exc
    except Exception as exc:  # noqa: BLE001 - report errors must not expose internal details
        log.error("spendsense: economics report failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="economics report failed") from exc


@router.get("/allowance/weather")
def allowance_weather_report(
    native: bool = Query(False, description="Read account usage through Hermes"),
) -> dict[str, Any]:
    """Allowance pace and runway for every stored account.

    Read-only: cycle position from billing-cycle maths, provider readings when
    probed, and pace forecasts only for USD cost rules with reliable coverage.
    ``native=true`` asks Hermes for its own account reading, like the
    memberships view; it is off by default so a plain render never triggers
    a provider call.
    """
    try:
        return allowance_weather.build_weather_report(native=native)
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except CatalogueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LedgerUnavailable as exc:
        raise HTTPException(status_code=503, detail="allowance call store unavailable") from exc
    except Exception as exc:  # noqa: BLE001 - report errors must not expose internal details
        log.error("spendsense: allowance weather failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="allowance weather failed") from exc


@router.get("/reports/digest")
def digest_report(
    days: int = Query(30, description="Trailing window in days: 7 or 30"),
    lang: str = Query("en", pattern="^(en|zh)$", description="Report language"),
    selected: str | None = Query(None, max_length=7000),
) -> dict[str, Any]:
    """A readable Markdown digest assembled from existing reports.

    Read-only: usage, value, spending, fees and allowance figures are
    transmitted from the analytics, economics and weather builders. Only
    stored data is reported; provider readings are never probed.
    """
    if days not in (7, 30):
        raise HTTPException(status_code=400, detail="days must be 7 or 30")
    ids = _parse_project_selection(selected)
    try:
        return digest.build_digest(days=days, lang=lang, **({"project_ids": ids} if ids is not None else {}))
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    except CatalogueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LedgerUnavailable as exc:
        raise HTTPException(status_code=503, detail="digest call store unavailable") from exc
    except Exception as exc:  # noqa: BLE001 - report errors must not expose internal details
        log.error("spendsense: digest failed: " + " | ".join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail="digest failed") from exc


@router.get("/membership/fx")
def fx_rates() -> dict[str, Any]:
    """User-supplied FX rates: the only conversion source economics uses."""
    doc = economics.load_fx()
    if doc.get("error"):
        raise HTTPException(status_code=503, detail=doc["error"])
    return {"ok": True, **doc}


@router.put("/membership/fx")
def fx_save(body: dict[str, Any], if_rev: str | None = Query(None)) -> dict[str, Any]:
    """Replace the whole FX document. Every rate needs a date and a source.

    ``if_rev`` must match the stored revision (409 on mismatch), mirroring
    membership saves, so two editors cannot silently lose each other's rates.
    """
    try:
        result = economics.save_fx(body.get("rates", []), if_rev=if_rev or body.get("rev"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except economics.FxConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AtomicWriteUncertain as exc:
        raise HTTPException(status_code=503, detail="fx_write_uncertain: reload saved rates before retrying") from exc
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    return {"ok": True, **result}


@router.get("/billing/summary")
def billing_summary(days: int = Query(30, ge=1, le=365)) -> dict[str, Any]:
    """Billing evidence, pricing provenance and coverage; no charts."""
    span = days
    for profile in billing.load_profiles().get("profiles", []):
        if profile.get("billing_cycle"):
            span = max(span, 32)
    try:
        # The evidence must be classified with the same membership scope the
        # analytics endpoints use: without it a paid membership's routes price
        # as catalogue spend and every call falls to the unknown billing kind.
        route_arrangements = members.route_arrangements_payload()
        route_kinds = members.route_kinds_payload()
        report = build_analytics_report(days=span,
                                        route_arrangements=route_arrangements or None,
                                        route_kinds=route_kinds or None)
    except LedgerUnavailable as exc:
        raise HTTPException(status_code=503, detail="billing call store unavailable") from exc
    try:
        membership_fees = members.fee_summary_payload()
    except (StoreUnreadable, LockUnavailable) as exc:
        raise _store_unreadable(exc) from exc
    billing_report = dict(report.get("billing") or {})
    usd_month = membership_fees.get("totals_by_currency_period", {}).get("USD/month")
    billing_report["subscription_fees_usd"] = usd_month
    billing_report["fees_by_profile"] = {}
    billing_report["membership_fees"] = membership_fees
    billing_report["legacy_membership_arrangements_ignored"] = int(
        billing_report.get("legacy_membership_arrangements_ignored") or 0
    )
    evidence = dict(billing_report.get("evidence") or {})
    evidence["subscription_fee"] = {
        "usd": usd_month,
        "basis": "membership_catalogue_or_declared" if membership_fees.get("fees") else "none",
        "source": "Memberships is the only subscription-fee source; legacy arrangement copies are excluded",
    }
    billing_report["evidence"] = evidence
    return {"ok": True, "window": report.get("window"), "billing": billing_report,
            "scope": {"window_days": span, "cycle_basis": "Memberships fee period and account cycle"},
            "pricing_source": report.get("pricing_source"),
            "pricing_coverage": report.get("pricing_coverage"),
            "totals": report.get("totals")}


def _editable_billing_profiles(data: dict[str, Any]) -> list[dict[str, Any]]:
    invalid_ids = {issue["id"] for issue in billing.invalid_cycles(data)
                   if issue["scope"] == "profiles"}
    result = []
    for profile in data.get("profiles", []):
        entry = {**profile, "rev": profile.get("rev") or billing.profile_revision(profile)}
        if str(entry["id"]) in invalid_ids:
            # Keep the stored value intact until repair. Invalid values may
            # include non-finite numbers that cannot be sent as JSON.
            try:
                json.dumps(entry["billing_cycle"], allow_nan=False)
            except (TypeError, ValueError):
                # The recovery export uses this same payload. Keep an explicit
                # invalid day in it so restoring the export cannot imply day 1.
                entry["billing_cycle"] = {"day": None}
            entry["billing_cycle_invalid"] = True
        result.append(entry)
    return result


@router.get("/billing/profiles")
def billing_profiles() -> dict[str, Any]:
    data = billing.load_profiles()
    return {"ok": True, "profiles": _editable_billing_profiles(data),
            "invalid_billing_cycles": billing.invalid_cycles(data),
            "error": data.get("error") or "", "loaded": bool(data.get("loaded"))}


@router.post("/settings/erase-usage-ledger")
def erase_usage_ledger(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Erase the captured usage ledger and its baseline after exact confirmation.

    Removes usage.db plus WAL/SHM/journal sidecars; the next recorded call
    recreates a fresh store and recaptures the baseline. Memberships, plans,
    billing rules, budgets, FX rates, news and display preferences are
    untouched — this erases captured usage only.
    """
    if (body or {}).get("confirm") != store.ERASE_CONFIRMATION:
        raise HTTPException(status_code=400, detail="explicit confirmation is required")
    try:
        result = store.erase_ledger()
    except store.EraseBusy as exc:
        raise HTTPException(status_code=503, detail=f"erase_busy: {exc}") from exc
    except OSError as exc:
        raise HTTPException(
            status_code=503,
            detail="erase_uncertain: reload and verify usage data before retrying",
        ) from exc
    return {"ok": True, **result,
            "retained": ["memberships", "plans and fees", "billing rules", "budgets",
                         "FX rates", "news", "display preferences", "Hermes profile data",
                         "provider credentials", "catalogue"]}


@router.post("/settings/reset-user-data")
def reset_user_data(body: dict[str, Any]) -> dict[str, Any]:
    """Clear plugin-entered settings only after explicit recovery confirmation."""
    if body.get("confirm") != "RESET_USER_ENTERED_DATA":
        raise HTTPException(status_code=400, detail="explicit confirmation is required")
    try:
        result = user_data.reset_user_data()
    except (StoreUnreadable, billing.ProfileStoreUnreadable, budgets.BudgetStoreUnreadable) as exc:
        raise HTTPException(status_code=503, detail=f"store_unreadable: {exc}") from exc
    except OSError as exc:
        raise HTTPException(
            status_code=503,
            detail="reset_uncertain: reload and verify user data before retrying",
        ) from exc
    return {"ok": True, **result,
            "retained": ["captured usage ledger", "Hermes profile data", "provider credentials", "catalogue"]}


@router.put("/billing/profiles/{profile_id}")
def billing_save(profile_id: str, profile: dict[str, Any],
                 if_rev: str | None = Query(None)) -> dict[str, Any]:
    profile = {**profile, "id": profile_id}
    try:
        result = billing.save_profile(profile, if_rev=if_rev or profile.get("rev"))
    except billing.ProfileConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except billing.ProfileStoreUnreadable as exc:
        raise HTTPException(status_code=503, detail=f"store_unreadable: {exc}") from exc
    except AtomicWriteUncertain as exc:
        raise HTTPException(status_code=503, detail="billing_write_uncertain: reload billing profiles before retrying") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "profiles": _editable_billing_profiles(result)}


@router.delete("/billing/profiles/{profile_id}")
def billing_delete(profile_id: str) -> dict[str, Any]:
    try:
        result = billing.delete_profile(profile_id)
        return {"ok": True, **result, "profiles": _editable_billing_profiles(result)}
    except billing.ProfileStoreUnreadable as exc:
        raise HTTPException(status_code=503, detail=f"store_unreadable: {exc}") from exc
    except AtomicWriteUncertain as exc:
        raise HTTPException(status_code=503, detail="billing_write_uncertain: reload billing profiles before retrying") from exc


# Advisory only: none of these routes can interrupt provider calls.
def _budget_call(operation):
    """Translate budget errors into API statuses without leaking storage details."""
    try:
        return operation()
    except budgets.BudgetConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except budgets.BudgetStoreUnreadable as exc:
        raise HTTPException(status_code=503, detail='budget_store_unreadable') from exc
    except budgets.BudgetStoreDurabilityError as exc:
        raise HTTPException(status_code=503,
                            detail='budget_write_uncertain: reload budget settings before retrying') from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail='budget_not_found') from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail='budget_store_unavailable') from exc
    except Exception as exc:
        log.error('spendsense: budget operation failed: ' + ' | '.join(traceback.format_exc().splitlines()))
        raise HTTPException(status_code=500, detail='budget_operation_failed') from exc


@router.get('/budgets')
def budget_list():
    """Return local budget configuration and its concurrency revision."""
    return _budget_call(lambda: {'ok': True, **budgets.load()})


@router.get('/budgets/status')
@router.get('/forecast')
def budget_status():
    """Return monthly statuses, forecasts and explicit evidence refusal states."""
    route_arrangements = members.route_arrangements_payload()
    now = time.time()
    key = budgets_key(arrangements=route_arrangements or None, now=now)
    return REPORT_FLIGHT.run(key, lambda: _budget_call(
        lambda **kw: forecast.build_report(
            route_arrangements=route_arrangements or None, now=now, **kw)))


@router.put('/budgets/{budget_id}')
def budget_save(budget_id: str, body: dict[str, Any], if_rev: str = Query(...)):
    """Create or replace one budget only at the supplied store revision."""
    return _budget_call(lambda: {'ok': True, **budgets.mutate(budget_id, budget=body, if_rev=if_rev)})


@router.delete('/budgets/{budget_id}')
def budget_delete(budget_id: str, if_rev: str = Query(...)):
    """Remove one budget only if the caller holds the current revision."""
    return _budget_call(lambda: {'ok': True, **budgets.mutate(budget_id, if_rev=if_rev)})


@router.post('/budgets/{budget_id}/dismiss')
def budget_dismiss(budget_id: str, body: dict[str, Any], if_rev: str = Query(...)):
    """Persist a cycle-scoped local alert dismissal with revision protection."""
    def dismiss():
        """Validate the current monthly cycle before storing its dismissal."""
        import time
        doc = budgets.load()
        budget = next((b for b in doc['budgets'] if b['id'] == budget_id), None)
        if budget is None:
            raise KeyError(budget_id)
        if budget['scope'] == 'session' or body.get('cycle') != forecast.cycle_bounds(budget, time.time())['id']:
            raise ValueError('dismissal must refer to the current monthly cycle')
        return {'ok': True, **budgets.mutate(budget_id, if_rev=if_rev, dismissal=body)}
    return _budget_call(dismiss)

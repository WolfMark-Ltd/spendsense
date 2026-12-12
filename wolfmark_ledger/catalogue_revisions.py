"""Staged catalogue revisions: diff, review, approve, activate, roll back.

The active catalogue is ``catalogue/plans.json``. A *revision* is a document
under ``catalogue/revisions/`` holding what was observed, what would change and
who decided. Activation is the only function that writes the active file, and it
refuses unless the revision passed validation and every blocking change carries a
recorded decision.

Personal fee overrides live in ``memberships.json`` and are never read or written
here, so a catalogue refresh cannot reprice an account even by accident.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import Any, Iterable, Iterator, Mapping, Optional

from . import catalogue_sources as sources_mod
from . import membership as mem
from .generator_output import _directory
from .atomic_file import AtomicWriteUncertain, atomic_writer, sync_parent_directory
from .filelock import LockUnavailable
from .filelock import locked as _locked

REVISIONS_DIR = "revisions"
HISTORY_DIR = "history"

#: Per-thread re-entrancy depth for :func:`_revision_write_lock`. ``filelock``
#: cannot be acquired twice on one file, but activation deliberately holds the
#: lock across a publication helper that takes it again. Keyed by thread and
#: path: a *different* thread must still contend for the real lock.
_REVISION_LOCK_DEPTH: dict[tuple[int, str], int] = {}

#: Materiality by change kind. Anything except cosmetic blocks activation until
#: the owner decides.
MATERIALITY = {
    "price_changed": "material",
    "currency_changed": "material",
    "period_changed": "material",
    "allowance_changed": "material",
    "window_changed": "material",
    "restrictions_changed": "material",
    "access_changed": "material",
    "plan_removed": "material",
    "retired": "material",
    "plan_added": "review",
    "verification_changed": "review",
    "name_changed": "cosmetic",
    "notes_changed": "cosmetic",
}


#: Fields a correction may touch, with the class of change each represents.
#: A correction is an authored change with cited evidence, used where no parser
#: can produce the observation (a plan reclassified, a source that cannot price).
CORRECTION_FIELDS = {
    "kind": "material",
    "billing_arrangement": "material",
    "name": "cosmetic",
    "source_id": "material",
    "verification_note": "review",
    "price": "material",
    "access": "material",
    "model_restrictions": "material",
    # An authored correction can also record the three plan properties the
    # parser diff cannot produce: a lifecycle status (retirement), per-seat
    # pricing, and a published allowance window. Each is validated by the
    # catalogue loader like any other value.
    "verification_status": "material",
    "seat_pricing": "material",
    "windows": "material",
}

#: Correction field -> diff action. Default is ``<field>_changed``.
CORRECTION_ACTIONS = {
    "verification_status": "verification_changed",
}

#: Actions in ``build_candidate`` that copy the authored value straight in.
AUTHORED_FIELD_ACTIONS = ("verification", "seat_pricing", "windows")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------

def _money(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _change(plan_id: str, family: str, action: str, *, before: Any = None, after: Any = None,
            evidence: Mapping[str, Any] | None = None, summary: str = "", materiality: Optional[str] = None) -> dict:
    return {
        "key": f"{action}:{plan_id}",
        "plan_id": plan_id,
        "family": family,
        "action": action,
        "materiality": materiality or MATERIALITY.get(action, "review"),
        "before": before,
        "after": after,
        "evidence": dict(evidence or {}),
        "summary": summary,
    }


def _name(value: Any) -> str:
    return str(value or "").replace("×", "x").strip().lower()


def _price_text(price: Mapping[str, Any] | None) -> str:
    price = price or {}
    amount = price.get("amount")
    if amount is None:
        return "no published price"
    currency = price.get("currency") or "USD"
    period = price.get("period") or "month"
    return f"{amount:g} {currency}/{period}"


def compare_family(observed: Mapping[str, Any], catalogue: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Changes for one family between an observation and the approved catalogue."""
    family = str(observed.get("family") or "")
    evidence = {"source_id": observed.get("source_id"), "url": observed.get("url"),
                "retrieved_at": observed.get("retrieved_at"), "sha256": observed.get("sha256")}
    approved = {p["id"]: p for p in (catalogue.get("plans") or []) if p.get("provider_family") == family}
    seen: set[str] = set()
    t = seen
    changes: list[dict[str, Any]] = []

    for row in observed.get("plans") or []:
        pid = str(row.get("id") or "")
        if not pid:
            continue
        seen.add(pid)
        current = approved.get(pid)
        observed_price = {k: (row.get("price") or {}).get(k) for k in ("amount", "currency", "period")}
        if current is None:
            changes.append(_change(pid, family, "plan_added",
                                   after={"name": row.get("name"), "price": observed_price},
                                   evidence=evidence,
                                   summary=f"New plan {row.get('name')} at {_price_text(observed_price)}"))
            continue
        current_price = {k: (current.get("price") or {}).get(k) for k in ("amount", "currency", "period")}
        if _money(observed_price["amount"]) != _money(current_price["amount"]):
            changes.append(_change(pid, family, "price_changed", before=current_price, after=observed_price,
                                   evidence=evidence,
                                   summary=f"{current.get('name')}: {_price_text(current_price)} → "
                                           f"{_price_text(observed_price)}"))
        for field, action in (("currency", "currency_changed"), ("period", "period_changed")):
            if observed_price[field] != current_price[field] and _money(observed_price["amount"]) is not None:
                changes.append(_change(pid, family, action, before=current_price.get(field),
                                       after=observed_price.get(field), evidence=evidence,
                                       summary=f"{current.get('name')}: {field} {current_price.get(field)} → "
                                               f"{observed_price.get(field)}"))
        # "Max 10×" and "Max 10x" are the same plan; only a real rename is cosmetic news.
        status = str((current.get("verification") or {}).get("status"))
        corroborated = (not observed.get("provisional") and _money(observed_price["amount"]) is not None
                        and _money(observed_price["amount"]) == _money(current_price["amount"])
                        and observed_price["currency"] == current_price["currency"]
                        and observed_price["period"] == current_price["period"])
        if corroborated and status in ("provisional", "unverified"):
            # The page now states the price we already hold, so the record can
            # move from provisional to verified — with today's evidence.
            t.add(f"verification_changed:{pid}")
            changes.append(_change(
                pid, family, "verification_changed",
                before={"status": status, "checked_at": (current.get("verification") or {}).get("checked_at")},
                after={"status": "verified",
                       "checked_at": str((observed.get("retrieved_at") or ""))[:10] or None,
                       "source_id": observed.get("source_id")},
                evidence=evidence,
                summary=f"{current.get('name')}: {status} → verified from {observed.get('source_id')}",
                materiality="review"))

        if row.get("name") and _name(row["name"]) != _name(current.get("name")):
            changes.append(_change(pid, family, "name_changed", before=current.get("name"), after=row["name"],
                                   evidence=evidence,
                                   summary=f"Plan renamed: {current.get('name')} → {row['name']}",
                                   materiality="cosmetic"))

    custom_quoted = {str(x) for x in (observed.get("custom_quote_plans") or [])}
    for pid, plan in sorted(approved.items()):
        if pid in seen:
            continue
        if str((plan.get("verification") or {}).get("status")) == "retired":
            continue
        if pid in custom_quoted:
            # Sold by quote, so the table can never list it. Recorded as a source
            # property by observe(), not re-reported as a change on every run.
            continue
        ambiguous = not observed.get("complete")
        changes.append(_change(
            pid, family, "plan_removed",
            before={"name": plan.get("name"), "price": plan.get("price")},
            evidence=evidence,
            summary=(f"{plan.get('name')} is absent from {observed.get('source_id')}"
                     + (" — that source does not enumerate the whole family, so this may be incomplete"
                        if ambiguous else "")),
            materiality="ambiguous" if ambiguous else "material"))

    if observed.get("provisional"):
        for change in changes:
            if change["materiality"] in ("material", "review"):
                change["materiality"] = "ambiguous"
                change["summary"] += " (source marked provisional in the register)"
    return changes


def diff_report(observations: Iterable[Mapping[str, Any]], catalogue: Mapping[str, Any]) -> dict[str, Any]:
    changes: list[dict[str, Any]] = []
    for observed in observations:
        changes.extend(compare_family(observed, catalogue))
    changes.sort(key=lambda c: (c["family"], c["plan_id"], c["action"]))
    counts = {"material": 0, "ambiguous": 0, "review": 0, "cosmetic": 0}
    for change in changes:
        counts[change["materiality"]] = counts.get(change["materiality"], 0) + 1
    blocking = [c["key"] for c in changes if c["materiality"] in ("material", "ambiguous")]
    return {"changes": changes, "counts": counts, "blocking": blocking,
            "requires_owner": bool(blocking)}


# ---------------------------------------------------------------------------
# Candidate construction
# ---------------------------------------------------------------------------

def build_candidate(catalogue: Mapping[str, Any], observations: Iterable[Mapping[str, Any]],
                    report: Mapping[str, Any], decisions: Mapping[str, str],
                    *, version: str) -> dict[str, Any]:
    """Apply accepted changes to a copy of the catalogue.

    A rejected (or undecided) material change keeps the approved value: the
    candidate is assembled from decisions, not from whatever the page said.
    """
    plans = {p["id"]: json.loads(json.dumps(p)) for p in catalogue.get("plans") or []}
    families = {str(o.get("family")): o for o in observations}
    accepted = {k for k, v in (decisions or {}).items() if str(v).lower() == "accept"}
    price_checks: dict[str, dict[str, Any]] = {}
    # An explicit, accepted verification status (above all a retirement) is a
    # lifecycle decision. Price corroboration must not overwrite it.
    explicit_verification: dict[str, dict[str, Any]] = {}
    # A retirement note describes the retirement. If the retirement is not
    # accepted, the note must not be installed over the existing wording.
    retirement_keys = {str(item.get("plan_id")): str(item.get("key"))
                       for item in report.get("changes") or []
                       if item.get("action") == "verification_changed"
                       and (item.get("after") or {}).get("status") == "retired"}
    changes_by_plan: dict[str, list[dict[str, Any]]] = {}
    for item in report.get("changes") or []:
        changes_by_plan.setdefault(str(item.get("plan_id")), []).append(item)

    for change in report.get("changes") or []:
        pid = change["plan_id"]
        action = change["action"]
        if change["materiality"] in ("material", "ambiguous") and change["key"] not in accepted:
            continue
        if change["materiality"] in ("cosmetic", "review") and str((decisions or {}).get(change["key"], "accept")).lower() == "reject":
            continue
        evidence_source = (change.get("evidence") or {}).get("source_id")
        if action == "plan_removed":
            plans.pop(pid, None)
        elif action == "plan_added":
            authored = (change.get("after") or {}).get("plan")
            if isinstance(authored, Mapping):
                # An authored row carries its own price, seats and allowances;
                # the loader below is the authority on whether it is valid.
                row = json.loads(json.dumps(dict(authored)))
                row.setdefault("provider_family", change["family"])
                row.setdefault("kind", "subscription")
                row.setdefault("billing_cycle", {"anchor_day": None,
                                                 "period": (row.get("price") or {}).get("period") or "month"})
                row.setdefault("entitlements", {"models": {}, "reset_policy": {}, "windows": [], "verification": {}})
                row.setdefault("verification", {"status": "unverified", "checked_at": None,
                                                "source_id": evidence_source,
                                                "notes": "Added by a reviewed correction."})
                row.setdefault("access", {"cli": None, "provider_api": None})
                row.setdefault("effective_from", None)
                row.setdefault("effective_to", None)
                row.setdefault("model_restrictions", [])
                row.setdefault("notes", "")
                row.setdefault("route_slugs", [change["family"]])
                plans[pid] = row
                continue
            observed = next((r for r in families.get(change["family"], {}).get("plans") or []
                             if r.get("id") == pid), None)
            if observed:
                plans[pid] = {
                    "id": pid, "provider_family": change["family"], "route_slugs": [change["family"]],
                    "name": observed.get("name") or pid, "kind": "subscription",
                    "price": observed.get("price") or {"amount": None, "currency": None, "period": "month"},
                    "billing_cycle": {"anchor_day": None, "period": (observed.get("price") or {}).get("period") or "month"},
                    "entitlements": {"verification": {"status": "unverified", "source_id": evidence_source,
                                                      "checked_at": None,
                                                      "notes": "Added by a catalogue revision; entitlements not yet captured."},
                                     "windows": [], "models": {}, "reset_policy": {}},
                    "verification": {"status": "unverified", "checked_at": None, "source_id": evidence_source,
                                     "notes": "Added by a catalogue revision; review the price before verifying."},
                    "access": {"cli": None, "provider_api": None},
                    "effective_from": None, "effective_to": None, "model_restrictions": [],
                    "notes": "New plan observed by the catalogue check.",
                }
        elif action == "verification_refreshed" and pid in plans:
            # A refresh advances only the date it was checked. Copying the whole
            # block could restore a stale status over an accepted promotion.
            after = change.get("after") or {}
            verification = dict(plans[pid].get("verification") or {})
            if "checked_at" in after:
                verification["checked_at"] = after["checked_at"]
            plans[pid]["verification"] = verification
        elif action.endswith("_changed") and pid in plans and action not in ("price_changed", "currency_changed", "period_changed"):
            row = plans[pid]
            field = action[:-len("_changed")]
            if field == "kind":
                row["kind"] = change.get("after")
            elif field == "billing_arrangement":
                row["billing_arrangement"] = change.get("after")
            elif field == "name":
                row["name"] = change.get("after")
            elif field == "source_id":
                row["verification"] = {**row.get("verification", {}), "source_id": change.get("after"),
                                       "checked_at": None,
                                       # The old verification was against the old page.
                                       "status": "unverified"}
            elif field == "verification":
                row["verification"] = {**(row.get("verification") or {}),
                                       **(change.get("after") or {})}
                explicit_verification[pid] = dict(change.get("after") or {})
            elif field == "verification_note":
                retirement_key = retirement_keys.get(pid)
                if retirement_key and retirement_key not in accepted:
                    # The note says the plan is retired; without that decision
                    # the existing status and description must stay together.
                    continue
                row["verification"] = {**row.get("verification", {}), "notes": change.get("after")}
            elif field in ("access", "model_restrictions"):
                row[field] = change.get("after")
            elif field == "seat_pricing":
                row["seat_pricing"] = change.get("after")
            elif field == "windows":
                entitlements = dict(row.get("entitlements") or {})
                entitlements["windows"] = change.get("after") or []
                row["entitlements"] = entitlements
        elif pid in plans:
            row = plans[pid]
            if action == "price_changed":
                after = change.get("after") or {}
                price = {**(row.get("price") or {}), "amount": after.get("amount")}
                before = change.get("before") or {}
                authored = bool(change.get("authored")) or (
                    isinstance(before, dict)
                    and _money(before.get("amount")) is None
                    and _money(after.get("amount")) is None)
                if authored or _money(after.get("amount")) is not None:
                    separate_actions = {item.get("action") for item in changes_by_plan.get(pid, [])}
                    for field, field_action in (("currency", "currency_changed"), ("period", "period_changed")):
                        if (authored or field_action not in separate_actions) and field in after:
                            price[field] = after[field]
                row["price"] = price
                price_checks[pid] = change
            elif action in ("currency_changed", "period_changed"):
                field = "currency" if action == "currency_changed" else "period"
                row["price"] = {**(row.get("price") or {}), field: change.get("after")}
                price_checks.setdefault(pid, change)
            elif action == "name_changed":
                row["name"] = change.get("after") or row["name"]

    for pid, change in price_checks.items():
        row = plans.get(pid)
        if row is None:
            continue
        if pid in explicit_verification:
            # The accepted lifecycle state (for example a retirement) stands;
            # the price itself was already applied above.
            continue
        if (row.get("verification") or {}).get("status") == "retired":
            # A retirement persists until an accepted verification change says
            # otherwise; a price-only revision must not revive the plan.
            continue
        observation = families.get(str(change.get("family")))
        observed_row = next((item for item in (observation or {}).get("plans") or []
                             if item.get("id") == pid), None)
        observed_price = observed_row.get("price") if observed_row else None
        corroborated = (observed_price is not None and not (observation or {}).get("provisional")
                        and _money(observed_price.get("amount")) is not None
                        and all(row["price"].get(field) == observed_price.get(field)
                                for field in ("amount", "currency", "period")))
        evidence_source = ((change.get("evidence") or {}).get("source_id")
                           or (observation or {}).get("source_id"))
        checked_at = str((observation or {}).get("retrieved_at") or
                         (change.get("evidence") or {}).get("retrieved_at") or "")[:10]
        row["verification"] = {**(row.get("verification") or {}),
                                "status": "verified" if corroborated else "unverified",
                                "checked_at": checked_at if corroborated else None,
                                "source_id": evidence_source,
                                "notes": (f"Price matches the accepted evidence from {evidence_source}."
                                          if corroborated else
                                          "Accepted price terms remain unverified; confirm the complete price.")}

    candidate = json.loads(json.dumps(catalogue))
    candidate["plans"] = sorted(plans.values(), key=lambda p: p["id"])
    candidate["catalogue_version"] = version
    candidate["generated_at"] = now_iso()
    candidate.setdefault("notes", [])
    candidate["notes"] = [*candidate["notes"],
                          f"{version}: staged by catalogue-maintain; {len(accepted)} accepted change(s)."]
    return candidate


# ---------------------------------------------------------------------------
# Revision store
# ---------------------------------------------------------------------------

def revisions_dir(catalogue_dir: Path | str) -> Path:
    return Path(catalogue_dir) / REVISIONS_DIR


def history_dir(catalogue_dir: Path | str) -> Path:
    return Path(catalogue_dir) / HISTORY_DIR


#: Published approval metadata, beside the revision records rather than among
#: them: ``list_revisions`` globs ``rev-*.json`` and a projection sharing that
#: name pattern would be read as a revision.
STATUS_DIR = "revision-status"

#: The projection is read-only operational metadata with no prices in it, so it
#: is world-readable while the record it comes from stays private.
STATUS_MODE = 0o644

#: The observer must be able to list and traverse the status directory, and
#: ``mkdir`` honours the writer's umask. The mode is set explicitly rather than
#: inherited so a restrictive root umask cannot hide every projection.
STATUS_DIR_MODE = 0o755

#: The revision directory must be *listable and searchable* by the observer:
#: it enumerates ``rev-*.json`` names and then ``stat``s each record to verify
#: the projection identity. Read and write stay with the owner, and record files
#: keep their own 0600 mode, so the directory grants names, never contents.
#:
#: ``0711`` was not enough. The observer runs as an unprivileged user and the
#: directory is root-owned, so ``glob`` silently returned no names at all and
#: every approval became unprovable again. ``0755`` is the minimum that lets it
#: enumerate; it is also no weaker than the ``0775`` the deployed tree already
#: used, while the records themselves are now private.
REVISIONS_DIR_MODE = 0o755

#: Fields carried into the projection. Approval decisions, never catalogue
#: content: the record also holds observations and the proposed price payload,
#: and those must not become readable just to answer "is this approved?".
STATUS_APPROVAL_FIELDS = ("by", "kind", "complete", "approved_at", "at")


def revision_status_dir(catalogue_dir: Path | str) -> Path:
    return Path(catalogue_dir) / STATUS_DIR


def _status_decisions(revision: Mapping[str, Any]) -> dict[str, str]:
    """The per-change verdicts, which are what "approved" actually means.

    A key without a recorded verdict is omitted rather than invented: the
    observer must be able to see that a blocking change is undecided, and an
    absent key says exactly that. Values are normalised to ``accept``/``reject``
    so a malformed record cannot smuggle a third word into published metadata.
    """
    decisions = revision.get("decisions")
    if not isinstance(decisions, Mapping):
        return {}
    out: dict[str, str] = {}
    for key, value in decisions.items():
        verdict = str(value or "").lower()
        if verdict in ("accept", "reject"):
            out[str(key)] = verdict
    return out


def _status_validation(revision: Mapping[str, Any]) -> dict[str, Any]:
    """Validation verdict and its problem count, without the problem prose.

    ``ok`` is the contract's own gate. ``outstanding`` counts the problems so a
    reader can tell "clean" from "refused for one reason" without the text,
    which can quote catalogue content. Publishing this is what stops a
    reject-all reconciled record presenting as approval evidence: the record's
    own contract verdict travels with the decision it qualifies.
    """
    validation = revision.get("validation")
    if not isinstance(validation, Mapping):
        return {"ok": False, "outstanding": 1,
                "method": "no recorded validation"}
    problems = validation.get("problems")
    count = len(problems) if isinstance(problems, (list, tuple)) else 0
    ok = validation.get("ok") is True
    out: dict[str, Any] = {"ok": ok, "outstanding": 0 if ok else max(count, 1)}
    method = validation.get("method")
    if isinstance(method, str) and method.strip():
        out["method"] = method.strip()[:200]
    return out


def record_identity(path: Path | str) -> dict[str, Any]:
    """Stat identity of a revision record, checkable without read access.

    The observer runs unprivileged and the record is 0600, so it cannot read
    the bytes to verify a content hash. It can ``stat`` the path, and an atomic
    replacement changes at least the inode (and normally the size and mtime),
    which is what lets a projection prove it still describes the record on
    disk. The fields are serialised with ``mtime_ns`` as a string because the
    value exceeds the exact integer range of some JSON readers.
    """
    return _stat_identity(os.stat(path, follow_symlinks=False))


def _stat_identity(stat: os.stat_result) -> dict[str, Any]:
    return {"dev": int(stat.st_dev), "ino": int(stat.st_ino),
            "size": int(stat.st_size), "mtime_ns": str(stat.st_mtime_ns)}


class _NotRegular(OSError):
    """A scan can skip this entry, but a named read must refuse it."""


_OPEN_FLAGS = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
               | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))


@contextmanager
def _open_regular(path: Path) -> Iterator[tuple[int, os.stat_result]]:
    """Bind the parent, then check and use one nonblocking file descriptor."""
    refused = _NotRegular(f"{path.name} is not a regular file; refusing to read it")
    with _directory(path.parent, create=False) as (parent, directory):
        name = parent / path.name if directory is None else path.name
        expected = os.lstat(path)
        if not S_ISREG(expected.st_mode):
            raise refused
        try:
            fd = os.open(name, _OPEN_FLAGS, dir_fd=directory)
        except OSError:
            if not S_ISREG(os.lstat(path).st_mode):
                raise refused from None
            raise
        try:
            opened = os.fstat(fd)
            if not S_ISREG(opened.st_mode):
                raise refused
            if not os.path.samestat(expected, opened):
                raise OSError(f"{path.name} changed during open")
            yield fd, opened
        finally:
            os.close(fd)


def _read_fd(fd: int, path: Path, limit: int | None = None) -> bytes:
    """Bound archive reads even if the file grows after fstat."""
    data = bytearray()
    if limit is None or os.fstat(fd).st_size <= limit:
        while limit is None or len(data) <= limit:
            count = 65536 if limit is None else min(65536, limit + 1 - len(data))
            chunk = os.read(fd, count)
            if not chunk:
                return bytes(data)
            data.extend(chunk)
    raise ValueError(f"{path.name} exceeds the {limit}-byte catalogue size limit")


def _read_regular_bytes(path: Path | str, *, limit: int | None = None) -> bytes:
    path = Path(path)
    try:
        with _open_regular(path) as (fd, _):
            return _read_fd(fd, path, limit)
    except _NotRegular as exc:
        raise ValueError(str(exc)) from None


def revision_status(revision: Mapping[str, Any], *,
                    identity: Optional[Mapping[str, Any]] = None
                    ) -> dict[str, Any]:
    """Approval metadata for one revision, safe to publish read-only.

    ``record_identity`` binds the projection to the exact record file on disk.
    Two atomic writes are not one operation: a process that dies between them,
    or any code that rewrites the record without the projection, leaves a
    projection that only *looks* like a decision. The identity is the part an
    unprivileged observer can verify with a stat call, so a stale projection is
    detected without reading the private record.
    """
    approvals = revision.get("approvals")
    named: list[dict[str, Any]] = []
    if isinstance(approvals, list):
        for item in approvals:
            if isinstance(item, dict):
                named.append({k: item.get(k) for k in STATUS_APPROVAL_FIELDS
                              if k in item})
    payload = {
        "revision_id": str(revision.get("revision_id") or ""),
        "status": revision.get("status"),
        "proposed_version": revision.get("proposed_version"),
        "applied_version": revision.get("applied_version"),
        "created_at": revision.get("created_at"),
        "approvals": named,
        # The contract's own verdict and the verdicts behind it. Without these
        # a record can look approved in the projection while ``_approved_record``
        # refuses it — the reconciled reject-all case is the concrete one.
        "validation": _status_validation(revision),
        "decisions": _status_decisions(revision),
    }
    if identity is not None:
        payload["record_identity"] = {
            "dev": int(identity["dev"]), "ino": int(identity["ino"]),
            "size": int(identity["size"]), "mtime_ns": str(identity["mtime_ns"]),
        }
    return payload


def _ensure_status_dir(catalogue_dir: Path | str, *, traverse: bool = True) -> Path:
    """Create and make usable the projection directory and its parent.

    Both directories are set explicitly: ``mkdir`` honours the caller's umask,
    and a service started with ``UMask=0077`` would otherwise create
    ``revisions/`` at 0700, which makes the observer's ``stat`` of a record fail
    no matter how readable the projection is. Record files keep their own mode;
    a searchable directory leaks names, not contents.

    ``traverse=False`` creates the directory without granting search permission
    on ``revisions/``. That is what a caller uses when it has *not* established
    that every record is private: the projection can still be written, but no
    new reader is admitted until the records have been narrowed.
    """
    revisions = revisions_dir(catalogue_dir)
    revisions.mkdir(parents=True, exist_ok=True)
    if os.name == "posix" and traverse:
        revisions.chmod(REVISIONS_DIR_MODE)
    directory = revision_status_dir(catalogue_dir)
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(STATUS_DIR_MODE)
    return directory


def _write_revision(path: Path, payload: Mapping[str, Any]) -> None:
    """Persist a revision record and its readable approval projection.

    Both are written from the same in-memory record, and the projection carries
    the record's stat identity, so a reader can prove the projection describes
    the file it can see. Writing them together is what makes the access
    durable: every future revision — staged, approved, activated or rolled
    back — publishes its own status without a separate deploy step.

    Order matters, and the projection is *invalidated first*. Two atomic writes
    are not one operation: a process that dies between them, or any writer that
    updates the record alone, would otherwise leave a projection that still
    reads as an approval for a record that has moved on. Removing the
    projection before touching the record means the only window in which a
    reader can see a record without a projection is a window in which no
    authority is claimed at all — which is exactly what the observer must
    report. The identity catches the remaining case, a projection that outlives
    its record by other means.

    The whole publication runs under the per-revision lock. Without it two
    overlapping writers could interleave between this record's replace and its
    stat, and this invocation would publish its own approval payload under the
    other writer's identity — a projection that verifies while describing a
    different decision.
    """
    catalogue_dir = path.parent.parent
    _require_catalogue_directory(path.parent, "catalogue revisions directory")
    _require_catalogue_directory(catalogue_dir / STATUS_DIR,
                                 "catalogue revision-status directory")
    with _revision_write_lock(path):
        # Repair first, widen second: the traversal this grants lets any local
        # account open a record whose own mode is still too wide, so every
        # writer — not just activation and backfill — has to narrow the records
        # before it admits a reader.
        status_dir = _ensure_observer_access(catalogue_dir)
        status_path = status_dir / path.name
        status_path.unlink(missing_ok=True)
        _write_plain_json(path, payload)
        identity = record_identity(path)
        _write_plain_json(status_path, revision_status(payload, identity=identity))
        status_path.chmod(STATUS_MODE)


def _is_revision_record(path: Path) -> bool:
    """True for ``catalogue/revisions/rev-*.json``."""
    return path.parent.name == REVISIONS_DIR and path.name.startswith("rev-")


def _write_plain_json(path: Path, payload: Mapping[str, Any]) -> None:
    with atomic_writer(path) as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write a sidecar; revision records keep their projection in step.

    Every caller of ``_write_json`` — including one added during a partial
    upgrade — goes through the same funnel, so no code path can update a
    revision record while leaving its published approval metadata behind.
    """
    if _is_revision_record(Path(path)):
        _write_revision(Path(path), payload)
        return
    _write_plain_json(Path(path), payload)


@contextmanager
def _revision_write_lock(path: Path) -> Iterator[None]:
    """Serialise one revision's record-plus-projection publication.

    The projection carries the record's identity, so the two writes must not
    interleave with another writer's: an overlapping write could replace the
    record between our replace and our stat, and this invocation would then
    publish its own approval payload under the other writer's identity.

    ``filelock`` is not re-entrant, and activation legitimately holds this lock
    across a call that would take it again. The outermost acquisition does the
    real locking; a nested one in the same thread is a no-op, which keeps the
    whole read-modify-write cycle serialised without deadlocking on itself.
    """
    if path.parent.name != REVISIONS_DIR or not _REVISION_ID_RE.fullmatch(path.stem):
        raise ValueError("catalogue revision lock path is not a revision record")
    _require_catalogue_directory(path.parent, "catalogue revisions directory")
    _require_plain_lock_target(path, "catalogue revision")
    key = (threading.get_ident(), str(path))
    depth = _REVISION_LOCK_DEPTH.get(key, 0)
    if depth:
        _REVISION_LOCK_DEPTH[key] = depth + 1
        try:
            yield
        finally:
            _REVISION_LOCK_DEPTH[key] -= 1
        return
    try:
        with _locked(path):
            _REVISION_LOCK_DEPTH[key] = 1
            try:
                yield
            finally:
                _REVISION_LOCK_DEPTH.pop(key, None)
    except LockUnavailable as exc:
        raise RuntimeError(f"catalogue revision lock unavailable: {exc}") from exc


def _read_record_with_identity(path: Path,
                               attempts: int = 3) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read a record only if its stat identity is stable across the read.

    Backfill reads records written before projections existed. A concurrent
    writer could replace the record between the read and the stat, which would
    bind the old decision to the new bytes. Requiring an identical stat before
    and after the read refuses that, and a later run retries the record.

    A decoded value that is not an object (``null``, a list, a bare string) is
    a ``ValueError`` so the caller counts it as one bad record and carries on:
    letting it through would raise ``AttributeError`` on the first ``.get`` and
    abandon the rest of the batch.
    """
    for _ in range(attempts):
        with _open_regular(path) as (fd, stat):
            before = _stat_identity(stat)
            data = _read_fd(fd, path)
            after = _stat_identity(os.fstat(fd))
        if before == after and record_identity(path) == after:
            payload = json.loads(data.decode("utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError(f"record is a {type(payload).__name__}, not an object")
            return payload, after
    raise OSError("record changed while it was being read")


def _projection_is_readable(path: Path) -> bool:
    """True when an unprivileged observer could actually read this projection.

    Three separate permissions must hold, and a matching file alone proves
    none of them:

    * the projection must be readable;
    * its own directory must be listable, or the observer cannot discover it;
    * the **revisions** directory must be listable *and* searchable: the
      observer enumerates ``rev-*.json`` names and then ``stat``s the record.
      At 0700 the stat fails; at 0711 the glob returns nothing at all, so every
      perfectly matching projection is equally useless.

    Leaving the last check out is how backfill reported every record
    "unchanged" while the observer could prove nothing about any of them.
    """
    if os.name != "posix":
        return True
    checks = ((path, 0o444), (path.parent, 0o555))
    for target, mask in checks:
        try:
            if target.stat().st_mode & mask != mask:
                return False
        except OSError:
            return False
    try:
        revisions = path.parent.parent / REVISIONS_DIR
        if revisions.stat().st_mode & 0o555 != 0o555:
            return False
    except OSError:
        return False
    return True


def backfill_revision_status(catalogue_dir: Path | str, *,
                             check: bool = False) -> dict[str, Any]:
    """Publish projections for revision records that predate them.

    Idempotent: a projection whose content already matches *and* is readable is
    left untouched. A matching but unreadable projection — the residue of a
    process that died between the atomic replace and the chmod — is repaired
    rather than counted as done, because otherwise the observer could never
    read it.

    Records are never modified. Runs where the records are readable (root in
    production); an unreadable or concurrently replaced record is reported and
    skipped rather than guessed at. The identity is re-checked immediately
    before publishing, and the whole record-plus-projection publication runs
    under the per-revision lock, so a race leaves no projection at all — the
    fail-safe state — rather than a projection claiming the wrong record.
    """
    _require_catalogue_directory(revisions_dir(catalogue_dir),
                                 "catalogue revisions directory")
    _require_catalogue_directory(revision_status_dir(catalogue_dir),
                                 "catalogue revision-status directory")
    records = sorted(revisions_dir(catalogue_dir).glob("rev-*.json"))
    status_dir = revision_status_dir(catalogue_dir)
    result: dict[str, Any] = {"records": len(records), "written": 0,
                              "would_write": 0, "unchanged": 0, "failed": 0,
                              "legacy_records_repaired": 0, "failures": []}
    # Record mode is repaired before anything is reported "unchanged": a record
    # the observer could read, in a directory it can search, is not a working
    # projection even when the JSON matches. Widening the directory is done
    # here too, and only after the records themselves are private.
    exposed = _legacy_record_modes(catalogue_dir)
    if check:
        result["legacy_records_repaired"] = len(exposed)
        private = not exposed
    else:
        try:
            result["legacy_records_repaired"] = _repair_legacy_record_modes(catalogue_dir)
            private = True
        except OSError as exc:
            result["failed"] += 1
            result["failures"].append(f"record mode repair: {exc}")
            # Traversal must not be granted while a record may still be readable.
            private = False
    for path in records:
        target = status_dir / path.name
        try:
            payload, identity = _read_record_with_identity(path)
            expected = revision_status(payload, identity=identity)
        except _NotRegular:
            continue
        except (OSError, ValueError) as exc:
            result["failed"] += 1
            result["failures"].append(f"{path.name}: {exc}")
            continue
        try:
            existing = json.loads(_read_regular_bytes(target).decode("utf-8-sig"))
        except (OSError, ValueError):
            existing = None
        if existing == expected and _projection_is_readable(target):
            result["unchanged"] += 1
            continue
        if check:
            result["would_write"] += 1
            continue
        try:
            with _revision_write_lock(path):
                _ensure_status_dir(catalogue_dir, traverse=private)
                if record_identity(path) != identity:
                    raise OSError("record changed while the projection was built")
                _write_plain_json(target, expected)
                target.chmod(STATUS_MODE)
        except (OSError, RuntimeError) as exc:
            result["failed"] += 1
            result["failures"].append(f"{path.name}: {exc}")
            continue
        result["written"] += 1
    if not check:
        # Widening the directory is the last step, after every record is private.
        # A run that could not establish privacy writes no traversal at all: the
        # observer stays blind, which is the fail-safe state, rather than being
        # admitted to a directory of readable records.
        try:
            _ensure_status_dir(catalogue_dir, traverse=private)
        except OSError as exc:
            result["failed"] += 1
            result["failures"].append(f"observer access: {exc}")
    return result


def list_revisions(catalogue_dir: Path | str) -> list[dict[str, Any]]:
    out = []
    for path in _record_candidates(catalogue_dir):
        try:
            out.append(json.loads(_read_regular_bytes(path).decode("utf-8-sig")))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda r: str(r.get("created_at")), reverse=True)


def load_revision(catalogue_dir: Path | str, revision_id: str) -> dict[str, Any]:
    path = _revision_record_path(catalogue_dir, revision_id)
    try:
        data = _read_regular_bytes(path)
    except FileNotFoundError:
        raise KeyError(revision_id) from None
    return json.loads(data.decode("utf-8-sig"))


def _read_raw(path: Path | str, *, archive: bool = False) -> tuple[bytes, dict[str, Any]]:
    """Read a persisted catalogue file as stored bytes plus parsed content.

    The loader normalises (drops top-level notes, fills plan defaults), so
    anything the workflow persists must start from these raw bytes — never
    from a loaded catalogue — or activation would corrupt what it saves.
    """
    raw_bytes = _read_regular_bytes(path, limit=sources_mod.SOURCE_MAX_BYTES if archive else None)
    return raw_bytes, json.loads(raw_bytes.decode("utf-8-sig"))


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    """Write bytes atomically: temp file in the destination directory, then replace."""
    with atomic_writer(path, "wb") as handle:
        handle.write(data)


def serialised_bytes(payload: Mapping[str, Any]) -> bytes:
    """The exact bytes ``_write_plain_json`` publishes for a payload.

    Callers that need a digest of a file they are about to write must hash this,
    not a second ``json.dumps``: text mode translates newlines on Windows, so a
    separately serialised digest can describe bytes that never reach the disk.
    """
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _ensure_archive(hist: Path | str, version: str, raw_bytes: bytes) -> Path:
    """Store raw bytes as the archive for ``version``, byte for byte.

    An archive that already holds the same content is reused untouched, so a
    rollback followed by another activation does not trip over its own
    history. An archive with different content is a genuine conflict and is
    never overwritten. Comparison is on parsed content so formatting alone
    never counts as a difference.
    """
    hist = Path(hist)
    _require_catalogue_directory(hist, "catalogue history directory")
    hist.mkdir(parents=True, exist_ok=True)
    archive = hist / f"plans-{version}.json"
    try:
        existing_bytes = _read_regular_bytes(archive, limit=sources_mod.SOURCE_MAX_BYTES)
    except FileNotFoundError:
        existing_bytes = None
    if existing_bytes is not None:
        try:
            existing = json.loads(existing_bytes.decode("utf-8-sig"))
        except ValueError:
            existing = None
        if existing != json.loads(raw_bytes.decode("utf-8-sig")):
            raise ValueError(
                f"history archive already exists with different content: {archive.name}")
        return archive
    if len(raw_bytes) > sources_mod.SOURCE_MAX_BYTES:
        raise ValueError(f"{archive.name} exceeds the {sources_mod.SOURCE_MAX_BYTES}-byte catalogue size limit")
    _write_bytes_atomic(archive, raw_bytes)
    return archive


def correction_report(catalogue: Mapping[str, Any], corrections: list[dict[str, Any]]) -> dict[str, Any]:
    """Diff authored corrections against the approved catalogue."""
    plans = {p["id"]: p for p in catalogue.get("plans") or []}
    changes = []
    authored_additions: set[str] = set()
    for correction in corrections:
        why = str(correction.get("why") or "").strip()
        evidence = dict(correction.get("evidence") or {})
        added = correction.get("add_plan")
        if added is not None:
            # A plan the vendor sells but no adapter observes: an authored row.
            # It is material, not merely "review", because an author — not a
            # parser — is asserting a price.
            if not isinstance(added, Mapping):
                raise ValueError("add_plan must be a plan object")
            plan_id = str(added.get("id") or "").strip()
            if not plan_id:
                raise ValueError("add_plan needs a plan id")
            if plan_id in plans:
                raise ValueError(f"add_plan targets existing plan {plan_id!r}")
            if plan_id in authored_additions:
                raise ValueError(f"add_plan proposes {plan_id!r} more than once")
            authored_additions.add(plan_id)
            for required in ("provider_family", "name", "price"):
                if not added.get(required):
                    raise ValueError(f"{plan_id}: add_plan needs {required}")
            if not why:
                raise ValueError(f"{plan_id}: an added plan needs a reason")
            if not evidence.get("source_id"):
                raise ValueError(f"{plan_id}: an added plan needs source evidence")
            authored_change = _change(
                plan_id, str(added.get("provider_family")), "plan_added",
                after={"plan": dict(added)},
                evidence=evidence,
                summary=(f"New plan {added.get('name')} at "
                         f"{_price_text(added.get('price'))} — {why}"),
                materiality="material")
            authored_change["authored"] = True
            changes.append(authored_change)
            continue
        plan_id = str(correction.get("plan_id") or "")
        field = str(correction.get("field") or "")
        if field not in CORRECTION_FIELDS:
            raise ValueError(f"{plan_id}: unknown correction field {field!r}")
        plan = plans.get(plan_id)
        if plan is None:
            raise ValueError(f"correction targets unknown plan {plan_id!r}")
        if not why:
            raise ValueError(f"{plan_id}.{field}: a correction needs a reason")
        before = _field_value(plan, field)
        value = correction.get("value")
        # ``verification_status`` is the one field whose stored shape is a dict:
        # the loader keeps status, checked_at, source_id and notes together.
        if field == "verification_status":
            after = {"status": value,
                     "checked_at": correction.get("checked_at",
                                                  (plan.get("verification") or {}).get("checked_at"))}
        elif field == "windows":
            after = _normalise_windows(value)
        else:
            after = value
        if before == after:
            continue
        if not evidence.get("source_id"):
            evidence["source_id"] = (plan.get("verification") or {}).get("source_id")
        action = CORRECTION_ACTIONS.get(field, f"{field}_changed")
        materiality = CORRECTION_FIELDS[field]
        if field == "verification_status" and isinstance(before, Mapping) \
                and isinstance(after, Mapping) and before.get("status") == after.get("status"):
            # The status did not move; only the date it was checked did. A
            # re-read is not a subscription change: it must never block
            # activation and must never become a news event.
            action = "verification_refreshed"
            materiality = "cosmetic"
        authored_change = _change(
            plan_id, str(plan.get("provider_family")), action,
            before=before, after=after, evidence=evidence,
            summary=f"{plan.get('name') or plan_id}: {field} {before!r} → {after!r} — {why}",
            materiality=materiality)
        authored_change["authored"] = True
        changes.append(authored_change)
    changes.sort(key=lambda c: (c["family"], c["plan_id"], c["action"]))
    counts = {"material": 0, "ambiguous": 0, "review": 0, "cosmetic": 0}
    for change in changes:
        counts[change["materiality"]] = counts.get(change["materiality"], 0) + 1
    blocking = [c["key"] for c in changes if c["materiality"] in ("material", "ambiguous")]
    return {"changes": changes, "counts": counts, "blocking": blocking,
            "requires_owner": bool(blocking)}


def _normalise_windows(windows: Any) -> list[dict[str, Any]]:
    """Structural window shape, in the loader's id order.

    The loader sorts windows by id and derives scope_explicit. Comparing or
    storing the authored order would re-report the same windows as a change on
    every re-stage.
    """
    entries = list(windows or [])
    if any(not isinstance(window, Mapping) for window in entries):
        raise ValueError("windows must be objects, not malformed entries")
    cleaned = [{k: v for k, v in window.items() if k != "scope_explicit"}
               for window in entries]
    return sorted(cleaned, key=lambda window: str(window.get("id") or ""))


def _field_value(plan: Mapping[str, Any], field: str) -> Any:
    if field == "kind":
        return plan.get("kind")
    if field == "billing_arrangement":
        return plan.get("billing_arrangement")
    if field == "name":
        return plan.get("name")
    if field == "source_id":
        return (plan.get("verification") or {}).get("source_id")
    if field == "verification_note":
        return (plan.get("verification") or {}).get("notes") or ""
    if field == "price":
        return {k: (plan.get("price") or {}).get(k) for k in ("amount", "currency", "period")}
    if field == "verification_status":
        verification = plan.get("verification") or {}
        return {"status": verification.get("status"),
                "checked_at": verification.get("checked_at")}
    if field == "seat_pricing":
        return plan.get("seat_pricing")
    if field == "windows":
        # The loader derives ``scope_explicit`` from ``scope``; compare and store
        # the authored shape rather than the derived one.
        return _normalise_windows((plan.get("entitlements") or {}).get("windows"))
    return plan.get(field)


_REVISION_ID_RE = re.compile(r"rev-[A-Za-z0-9._-]{1,100}")


def _normalise_requires(catalogue_dir: Path | str, requires: Optional[Iterable[str]],
                        *, revision_id: Optional[str] = None) -> list[str]:
    """Validate the revisions this one depends on.

    The dependency is a hard activation precondition, not a note: a dependent
    revision must not be applied on its own. Ids are stored in order and
    de-duplicated; an id that does not name a staged revision is an error, so a
    typo cannot become a silently unenforced dependency.
    """
    cleaned: list[str] = []
    for entry in requires or []:
        revision = str(entry or "").strip()
        if not revision:
            raise ValueError("required revision id is blank")
        if not _REVISION_ID_RE.fullmatch(revision):
            raise ValueError(f"required revision id is invalid: {revision!r}")
        if revision_id and revision == revision_id:
            raise ValueError("a revision cannot require itself")
        if revision in cleaned:
            continue
        try:
            load_revision(catalogue_dir, revision)
        except KeyError as exc:
            raise ValueError(f"required revision {revision} does not exist") from exc
        cleaned.append(revision)
    return cleaned


def _normalise_preconditions(requires: Iterable[str],
                             preconditions: Optional[Iterable[Mapping[str, Any]]],
                             *, revision_id: str) -> list[dict[str, Any]]:
    """Validate preconditions on a dependency's decisions and resulting state.

    Activating the predecessor is not enough: it may have accepted other changes
    while rejecting the one a dependent revision actually needs. A precondition
    names either an accepted decision on a required revision or a plan field the
    active catalogue must hold after that revision lands.
    """
    required_ids = list(requires)
    cleaned: list[dict[str, Any]] = []
    for entry in preconditions or []:
        if not isinstance(entry, Mapping):
            raise ValueError("a precondition must be an object")
        kind = str(entry.get("kind") or "")
        if kind == "decision":
            required = str(entry.get("revision_id") or "").strip()
            key = str(entry.get("key") or "").strip()
            if required not in required_ids:
                raise ValueError(f"precondition decision names {required or 'no revision'} outside requires")
            if not key:
                raise ValueError("precondition decision needs a decision key")
            cleaned.append({"kind": "decision", "revision_id": required, "key": key})
        elif kind == "plan_field":
            plan_id = str(entry.get("plan_id") or "").strip()
            field = str(entry.get("field") or "").strip()
            if not plan_id or not field or "value" not in entry:
                raise ValueError("precondition plan_field needs plan_id, field and value")
            if isinstance(entry.get("value"), (list, dict)):
                raise ValueError("precondition plan_field value must be a scalar")
            cleaned.append({"kind": "plan_field", "plan_id": plan_id, "field": field,
                            "value": entry.get("value")})
        else:
            raise ValueError(f"unknown precondition kind {kind!r}")
    return cleaned


def stage(catalogue_dir: Path | str, catalogue: Mapping[str, Any], observations: list[dict[str, Any]],
          snapshots: list[dict[str, Any]], *, note: str = "", version: Optional[str] = None,
          corrections: Optional[list[dict[str, Any]]] = None,
          requires: Optional[Iterable[str]] = None,
          preconditions: Optional[Iterable[Mapping[str, Any]]] = None) -> dict[str, Any]:
    """Write a staged revision. Never touches the active catalogue."""
    corrections = list(corrections or [])
    if corrections:
        authored = correction_report(catalogue, corrections)
        observed = diff_report(observations, catalogue)
        merged = {c["key"]: c for c in observed["changes"]}
        merged.update({c["key"]: c for c in authored["changes"]})
        changes = sorted(merged.values(), key=lambda c: (c["family"], c["plan_id"], c["action"]))
        counts = {"material": 0, "ambiguous": 0, "review": 0, "cosmetic": 0}
        for change in changes:
            counts[change["materiality"]] = counts.get(change["materiality"], 0) + 1
        report = {"changes": changes, "counts": counts,
                  "blocking": [c["key"] for c in changes if c["materiality"] in ("material", "ambiguous")],
                  "requires_owner": any(c["materiality"] in ("material", "ambiguous") for c in changes)}
    else:
        report = diff_report(observations, catalogue)
    base_version = str(catalogue.get("catalogue_version") or "")
    next_version = version or next_catalogue_version(base_version, catalogue_dir)
    revision_id = f"rev-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{_sha(json.dumps(report['changes'], sort_keys=True, default=str))}"
    required = _normalise_requires(catalogue_dir, requires, revision_id=revision_id)
    required_preconditions = _normalise_preconditions(
        required, preconditions, revision_id=revision_id)
    revision = {
        "revision_id": revision_id,
        "created_at": now_iso(),
        "status": "staged",
        "note": note,
        "base_version": base_version,
        "proposed_version": next_version,
        "sources": [{k: s.get(k) for k in ("source_id", "url", "retrieved_at", "http_status", "status", "sha256")}
                    for s in snapshots],
        "observations": observations,
        "corrections": corrections,
        "diff": report,
        "decisions": {},
        "approvals": [],
        "applied_version": None,
        "history": [],
    }
    if required:
        # A revision that only makes sense on top of another one (the prepaid
        # wallet after the retirement) names it, and activation enforces it.
        revision["requires"] = required
    if required_preconditions:
        revision["preconditions"] = required_preconditions
    _write_revision(revisions_dir(catalogue_dir) / f"{revision_id}.json", revision)
    return revision


def _version_key(version: str) -> tuple[str, int]:
    head, _, tail = str(version).rpartition(".")
    if head and tail.isdigit():
        return (head, int(tail))
    return (str(version), 0)


def _bump_version(version: str) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not version:
        return f"{today}.1"
    head, _, tail = str(version).rpartition(".")
    if head and tail.isdigit():
        return f"{head}.{int(tail) + 1}"
    return f"{today}.1"


def next_catalogue_version(version: str, catalogue_dir: Any = None,
                           archived_versions: Optional[Iterable[str]] = None) -> str:
    """Bump the trailing counter: 2026-10-30.3 → 2026-10-30.4, else today.1.

    Archived versions under ``history/`` count too: if the highest archived
    version exceeds the active one, advance past it instead of reusing a
    version that already has a history file.
    """
    archived: list[str] = []
    if archived_versions:
        archived.extend(str(v) for v in archived_versions)
    if catalogue_dir is not None:
        if isinstance(catalogue_dir, (list, tuple, set)):
            archived.extend(str(v) for v in catalogue_dir)
        else:
            try:
                hist = history_dir(catalogue_dir)
                if hist.is_dir():
                    for path in hist.glob("plans-*.json"):
                        archived.append(path.name)
            except Exception:
                pass
    cleaned: list[str] = []
    for entry in archived:
        name = str(entry).rsplit("/", 1)[-1]
        if name.endswith(".json"):
            name = name[:-len(".json")]
        if name.startswith("plans-"):
            name = name[len("plans-"):]
        if name and name != "unknown":
            cleaned.append(name)
    if cleaned:
        highest = max(cleaned, key=_version_key)
        if not version or _version_key(highest) > _version_key(version):
            return _bump_version(highest)
    return _bump_version(version)


# ---------------------------------------------------------------------------
# Validate / review / approve
# ---------------------------------------------------------------------------

def validate(revision: Mapping[str, Any], catalogue: Mapping[str, Any],
             decisions: Mapping[str, str] | None = None,
             *, catalogue_dir: Path | str | None = None) -> list[str]:
    """Everything that must hold before a revision may be activated."""
    problems: list[str] = []
    decisions = {str(k): str(v).lower() for k, v in (decisions if decisions is not None
                                                     else revision.get("decisions") or {}).items()}
    report = revision.get("diff") or {}
    if str(revision.get("status")) == "reconciled":
        if catalogue.get("catalogue_version") != revision.get("applied_version"):
            problems.append("active catalogue version no longer matches the reconciled record")
        for change in report.get("changes") or []:
            key = str(change.get("key") or "")
            if decisions.get(key) != "accept":
                problems.append(f"{key}: reconciled data needs explicit owner acceptance before publication")
        return problems
    for key in report.get("blocking") or []:
        verdict = decisions.get(key)
        if verdict not in ("accept", "reject"):
            problems.append(f"{key}: no decision recorded (accept or reject)")
    if str(revision.get("status")) not in ("staged", "approved"):
        problems.append(f"revision status is {revision.get('status')!r}")
    usable = [o for o in revision.get("observations") or [] if o.get("usable")]
    if not revision.get("observations") and not revision.get("corrections"):
        problems.append("no observations were captured")
    elif not usable and not revision.get("corrections"):
        problems.append("no source produced a usable observation")
    for change in report.get("changes") or []:
        if not (change.get("evidence") or {}).get("source_id"):
            problems.append(f"{change['key']}: change has no source evidence")
    if revision.get("requires"):
        if catalogue_dir is None:
            # Shape only: existence is proved where the directory is known
            # (staging, the CLI and activation itself).
            for entry in revision.get("requires") or []:
                revision_ref = str(entry or "").strip()
                if not _REVISION_ID_RE.fullmatch(revision_ref):
                    problems.append(f"dependency: required revision id is invalid: {revision_ref!r}")
                elif revision_ref == str(revision.get("revision_id") or ""):
                    problems.append("dependency: a revision cannot require itself")
        else:
            try:
                _normalise_requires(catalogue_dir, revision.get("requires"),
                                    revision_id=str(revision.get("revision_id") or ""))
            except (ValueError, OSError) as exc:
                problems.append(f"dependency: {exc}")
    if revision.get("preconditions"):
        try:
            _normalise_preconditions(revision.get("requires") or [],
                                     revision.get("preconditions"),
                                     revision_id=str(revision.get("revision_id") or ""))
        except (ValueError, TypeError) as exc:
            problems.append(f"precondition: {exc}")
    try:
        candidate = build_candidate(catalogue, revision.get("observations") or [], report,
                                    decisions, version=str(revision.get("proposed_version")))
        loaded = mem.load_plan_catalogue(candidate)
    except mem.CatalogueError as exc:
        problems.append(f"candidate catalogue is invalid: {exc}")
        loaded = None
    if loaded:
        ids = {p["id"] for p in loaded["plans"]}
        active_ids = {p["id"] for p in (catalogue.get("plans") or [])}
        for pid in active_ids - ids:
            plan = next(p for p in catalogue["plans"] if p["id"] == pid)
            if str((plan.get("verification") or {}).get("status")) != "retired":
                key = f"plan_removed:{pid}"
                if decisions.get(key) != "accept":
                    problems.append(f"{pid}: removed by the candidate without an accepted removal")
        for pid in ids - active_ids:
            key = f"plan_added:{pid}"
            if decisions.get(key) == "reject":
                problems.append(f"{pid}: added by the candidate despite a rejected addition")
        if loaded["catalogue_version"] == catalogue.get("catalogue_version"):
            problems.append("candidate version equals the active version")
    return problems


def review(revision: Mapping[str, Any]) -> dict[str, Any]:
    """Human-readable review payload: what changes, what it costs to be wrong."""
    report = revision.get("diff") or {}
    changes = []
    for change in report.get("changes") or []:
        changes.append({
            "key": change["key"],
            "family": change["family"],
            "plan_id": change["plan_id"],
            "action": change["action"],
            "materiality": change["materiality"],
            "summary": change["summary"],
            "before": change.get("before"),
            "after": change.get("after"),
            "evidence": change.get("evidence"),
            "decided": (revision.get("decisions") or {}).get(change["key"]),
        })
    return {
        "revision_id": revision.get("revision_id"),
        "status": revision.get("status"),
        "base_version": revision.get("base_version"),
        "proposed_version": revision.get("proposed_version"),
        "counts": report.get("counts") or {},
        "blocking": report.get("blocking") or [],
        "changes": changes,
        "sources": revision.get("sources") or [],
        "requires": revision.get("requires") or [],
        "preconditions": revision.get("preconditions") or [],
        "decisions": revision.get("decisions") or {},
        "approvals": revision.get("approvals") or [],
        "requires_owner": bool(report.get("blocking")) or revision.get("status") == "reconciled",
        "note": ("This is provenance-only reconciliation; explicitly accept each recorded change before publication."
                 if revision.get("status") == "reconciled" else
                 "Every blocking change needs accept or reject before activation."
                 if report.get("blocking") else "Nothing blocking: only additions or cosmetic changes."),
    }


def approve(catalogue_dir: Path | str, revision_id: str, decisions: Mapping[str, str], *,
            by: str, note: str = "", catalogue: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Record decisions and, if nothing blocks, mark the revision approved."""
    revision = load_revision(catalogue_dir, revision_id)
    if not str(by or "").strip():
        raise ValueError("an approval needs a named approver")
    # An activated revision is history: its decisions are part of the record the
    # approval contract checks for publication. Re-approving it would rewrite
    # the record as ``approved`` and turn a live catalogue into one whose
    # evidence is refused. Rollback is the way to revisit it.
    if str(revision.get("status")) in ("activated", "rollback"):
        raise ValueError(
            f"revision is {revision.get('status')}, not approvable; its decisions are "
            "part of the published record")
    clean = {str(k): str(v).lower() for k, v in decisions.items() if str(v).lower() in ("accept", "reject")}
    unknown = sorted(set(clean) - {c["key"] for c in (revision.get("diff") or {}).get("changes") or []})
    if unknown:
        raise ValueError("unknown change keys: " + ", ".join(unknown))
    revision = {**revision,
                "decisions": {**(revision.get("decisions") or {}), **clean},
                "history": [*(revision.get("history") or []),
                            {"action": ("owner_reviewed" if revision.get("status") == "reconciled"
                                        else "decided"),
                             "at": now_iso(), "by": by,
                             "decisions": clean, "note": note}]}
    blocking = (revision.get("diff") or {}).get("blocking") or []
    if revision.get("status") == "reconciled":
        target = Path(catalogue_dir) / "plans.json"
        raw_bytes, raw = _read_raw(target)
        active = mem.load_plan_catalogue(raw)
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if active.get("catalogue_version") != revision.get("applied_version"):
            raise ValueError("active catalogue version changed since provenance reconciliation")
        if digest != revision.get("active_catalogue_sha256"):
            raise ValueError("active catalogue checksum changed since provenance reconciliation")
        changes = (revision.get("diff") or {}).get("changes") or []
        # Reconciled data must be *accepted*, not merely decided: ``validate``
        # and ``_approved_record`` both refuse a rejected reconciled change, so
        # counting a ``reject`` as settled would publish ``complete: true`` for
        # a record the approval contract refuses.
        outstanding = [str(change.get("key") or "") for change in changes
                       if revision["decisions"].get(str(change.get("key") or ""))
                       != "accept"]
        problems = validate(revision, active, catalogue_dir=catalogue_dir)
        revision["approvals"] = [*(revision.get("approvals") or []),
                                 {"by": by, "at": now_iso(), "note": note,
                                  "kind": "owner_review", "complete": not outstanding,
                                  "outstanding": outstanding}]
        revision["validation"] = {"ok": not problems, "problems": problems,
                                  "method": "active catalogue loader and exact reconciled-file SHA-256"}
    else:
        outstanding = [k for k in blocking
                       if revision["decisions"].get(k) not in ("accept", "reject")]
        revision["status"] = "approved" if not outstanding else "staged"
        revision["approvals"] = [*(revision.get("approvals") or []),
                                 {"by": by, "at": now_iso(), "note": note,
                                  "complete": not outstanding, "outstanding": outstanding}]
        active = catalogue if catalogue is not None else _load_active(catalogue_dir)
        problems = validate(revision, active, catalogue_dir=catalogue_dir)
        revision["validation"] = {"ok": not problems, "problems": problems}
    record_path = revisions_dir(catalogue_dir) / f"{revision_id}.json"
    with _revision_write_lock(record_path):
        # Re-read under the write lock. Activation publishes the same record
        # under this lock, so without the re-read an approval that loaded
        # ``approved`` could write its stale copy *after* activation finished —
        # replacing a published record with an approvable one, and leaving the
        # live catalogue with evidence the contract refuses.
        latest = load_revision(catalogue_dir, revision_id)
        if str(latest.get("status")) in ("activated", "rollback"):
            raise ValueError(
                f"revision is {latest.get('status')}, not approvable; its decisions are "
                "part of the published record")
        _write_revision(record_path, revision)
    return revision


# ---------------------------------------------------------------------------
# Activate / roll back
# ---------------------------------------------------------------------------

def _load_active(catalogue_dir: Path | str) -> dict[str, Any]:
    return mem.load_plan_catalogue(Path(catalogue_dir) / "plans.json")


def _has_named_approval(revision: Mapping[str, Any]) -> bool:
    return any(isinstance(item, Mapping)
               and item.get("complete") is True
               and isinstance(item.get("by"), str)
               and item["by"].strip()
               for item in revision.get("approvals") or [])


def activation_problems(revision: Mapping[str, Any], catalogue: Mapping[str, Any],
                        catalogue_dir: Path | str, *,
                        raw_bytes: Optional[bytes] = None,
                        decisions: Mapping[str, str] | None = None) -> list[str]:
    """Every prerequisite for activation, in one place.

    ``validate`` proves the revision's content; this adds the financial gates:
    approved status, a complete named approval, approved ancestry and
    hash-bound dependencies. ``activate`` and the CLI ``validate`` both call
    this, so the command cannot report PASS for something activation refuses.
    """
    problems = validate(revision, catalogue, decisions, catalogue_dir=catalogue_dir)
    base = str(revision.get("base_version") or "")
    active_version = str(catalogue.get("catalogue_version") or "")
    if active_version != base:
        problems.append(
            f"revision base {base or 'unknown'} does not match the active catalogue "
            f"{active_version or 'unknown'}; re-stage against the current version")
    status = str(revision.get("status") or "")
    if status != "approved":
        problems.append(f"revision is {status or 'unknown'}, not approved")
    if not _has_named_approval(revision):
        problems.append("no complete named approval is recorded")
    if raw_bytes is None:
        raw_bytes = (Path(catalogue_dir) / "plans.json").read_bytes()
    evidence = ancestry_evidence(catalogue_dir, raw_bytes=raw_bytes)
    if evidence["state"] != "approved":
        problems.append(
            f"catalogue ancestry is not explicitly approved ({evidence['state']}): "
            f"{evidence['catalogue_version'] or 'unknown'} SHA-256 "
            f"{evidence['catalogue_sha256'][:12]}… needs exactly one hash-bound approved record")
    digest = evidence["catalogue_sha256"]
    dependencies: dict[str, Mapping[str, Any]] = {}
    for entry in revision.get("requires") or []:
        try:
            required_id = _normalise_requires(catalogue_dir, [entry],
                                              revision_id=str(revision.get("revision_id") or ""))[0]
        except (ValueError, OSError) as exc:
            problems.append(f"dependency: {exc}")
            continue
        try:
            dependency = load_revision(catalogue_dir, required_id)
        except KeyError:
            problems.append(f"required revision {required_id} is missing")
            continue
        dependencies[required_id] = dependency
        dep_status = str(dependency.get("status") or "")
        if dep_status != "activated":
            problems.append(f"required revision {required_id} is {dep_status!r}; activate it first")
            continue
        landed = str(dependency.get("applied_version") or "")
        if landed != base:
            problems.append(
                f"required revision {required_id} landed at {landed or 'unknown'}, not {base}; "
                f"re-stage this revision against {landed}")
        if dependency.get("active_catalogue_sha256") != digest:
            problems.append(
                f"required revision {required_id} did not produce the active catalogue bytes")
        if not _has_named_approval(dependency):
            problems.append(f"required revision {required_id} has no complete named approval")
    try:
        requirements = _normalise_preconditions(
            revision.get("requires") or [], revision.get("preconditions"),
            revision_id=str(revision.get("revision_id") or ""))
    except (ValueError, TypeError) as exc:
        problems.append(f"precondition: {exc}")
        requirements = []
    for requirement in requirements:
        kind = str(requirement.get("kind") or "")
        if kind == "decision":
            required_id = str(requirement.get("revision_id") or "")
            key = str(requirement.get("key") or "")
            dependency = dependencies.get(required_id)
            if dependency is None:
                continue
            if (dependency.get("decisions") or {}).get(key) != "accept":
                problems.append(
                    f"required decision {key} on {required_id} was not accepted")
        elif kind == "plan_field":
            plan_id = str(requirement.get("plan_id") or "")
            field = str(requirement.get("field") or "")
            expected = requirement.get("value")
            plan = next((item for item in catalogue.get("plans") or []
                         if item.get("id") == plan_id), None)
            if plan is None:
                problems.append(f"required plan {plan_id} is missing from the active catalogue")
                continue
            actual: Any = plan
            present = True
            for part in field.split("."):
                if not isinstance(actual, Mapping) or part not in actual:
                    present = False
                    break
                actual = actual[part]
            if not present:
                problems.append(f"required plan state {plan_id}.{field} does not exist")
            elif actual != expected:
                problems.append(
                    f"required plan state {plan_id}.{field} is {actual!r}, not {expected!r}")
    return problems


#: The record carries observations and the proposed price payload, so it stays
#: owner-only. Directory search permission never substitutes for this.
RECORD_MODE = 0o600

#: In-flight activation marker, kept beside the revision records. It exists so
#: that a process killed between the record publication and the catalogue
#: replacement leaves enough evidence to resolve the interrupted pair on the
#: next attempt, instead of a record that says "activated" beside a catalogue
#: that says otherwise. Owner-only: it names a not-yet-public version.
ACTIVATION_JOURNAL = "activation-journal.json"


def _journal_path(catalogue_dir: Path | str) -> Path:
    return revisions_dir(catalogue_dir) / ACTIVATION_JOURNAL


def _journal_write(path: Path, payload: Mapping[str, Any]) -> None:
    _write_plain_json(path, payload)


def _journal_clear(path: Path) -> None:
    """Remove the in-flight marker and make the removal as durable as we can.

    A crash that resurrects a cleared journal is not corruption — the next
    attempt resolves the same, already-consistent pair idempotently — but it
    does report a spurious "recovered", so the removal is synced. Failure to
    sync is not treated as an activation failure: both publications are already
    complete and the replay is harmless.
    """
    path.unlink(missing_ok=True)
    try:
        sync_parent_directory(path.parent)
    except OSError:
        pass


def _read_journal(path: Path) -> Optional[dict[str, Any]]:
    """The in-flight activation, or None when there is no journal.

    A *corrupt* journal is still a marker and returns ``{}``: the caller must
    resolve it rather than start a fresh activation over the top of it. A
    missing one is simply the normal case.

    A non-regular path is treated the same as a corrupt journal and is never
    opened. A checkout can carry a symlink at this name; following it would read
    an arbitrary file, and a FIFO would block the operator's activation. The
    caller refuses the empty marker and leaves the path for inspection.
    """
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    if not S_ISREG(mode):
        return {}
    try:
        text = _read_regular_bytes(path).decode("utf-8-sig")
    except (OSError, ValueError):
        return {}
    try:
        payload = json.loads(text)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _legacy_record_modes(catalogue_dir: Path | str) -> list[Path]:
    """Revision records any unprivileged reader could currently open.

    Records are meant to be 0600. A legacy file can still be 0644 from before
    that rule, and granting directory search permission only hides it while the
    directory stays 0700. Found by mode rather than by a maintained list, so a
    record created by any writer is covered.

    A name that is not a regular file is not a record and is skipped, so a
    planted link neither has its target reported nor blocks the real records.
    """
    if os.name != "posix":
        return []
    exposed = []
    for path in _record_candidates(catalogue_dir):
        try:
            with _open_regular(path) as (_, stat):
                if stat.st_mode & 0o077:
                    exposed.append(path)
        except (_NotRegular, FileNotFoundError):
            continue
        except OSError:
            # Unopenable by this process, e.g. group-readable but not by us:
            # report it from lstat so a check run still counts it as exposed.
            try:
                stat = os.stat(path, follow_symlinks=False)
            except OSError:
                continue
            if S_ISREG(stat.st_mode) and stat.st_mode & 0o077:
                exposed.append(path)
    return exposed


def _record_candidates(catalogue_dir: Path | str) -> list[Path]:
    """Every ``rev-*.json`` name, or none when ``revisions/`` is not a real directory."""
    revisions = revisions_dir(catalogue_dir)
    try:
        if not S_ISDIR(os.lstat(revisions).st_mode):
            return []
        return sorted(path for path in revisions.iterdir() if path.match("rev-*.json"))
    except FileNotFoundError:
        return []


def _repair_legacy_record_modes(catalogue_dir: Path | str) -> int:
    """Narrow every non-private revision record to 0600; return how many changed.

    The mode is checked and changed through one descriptor opened without
    following links, so a symlink is never narrowed in place of a record, even
    if the name is swapped after the glob. A regular record that cannot be
    opened raises: privacy is unproven, so no traversal may be granted.
    """
    if os.name != "posix":
        return 0
    repaired = 0
    for path in _record_candidates(catalogue_dir):
        try:
            with _open_regular(path) as (fd, stat):
                if stat.st_mode & 0o077:
                    if stat.st_nlink != 1:
                        raise OSError(f"refusing to chmod multiply linked record {path.name}")
                    os.fchmod(fd, RECORD_MODE)
                    repaired += 1
                if not os.path.samestat(stat, os.lstat(path)):
                    raise OSError(f"{path.name} changed during mode repair")
        except (_NotRegular, FileNotFoundError):
            continue
    return repaired


def _ensure_observer_access(catalogue_dir: Path | str) -> Path:
    """Make the record/projection pair observable, records still private.

    Search permission on ``revisions/`` is what lets the observer ``stat`` a
    record, but it also lets any local account open a record whose own mode is
    too wide. Widening the directory is therefore only safe once every record is
    private, so the repair runs first and the directory mode second — never the
    other way round. If the repair cannot run, the ``chmod`` raises and no
    traversal is granted.
    """
    _repair_legacy_record_modes(catalogue_dir)
    return _ensure_status_dir(catalogue_dir)


def _catalogue_holds(target: Path, expected: bytes) -> Optional[bool]:
    """True/False when the catalogue can be read, None when it cannot.

    Recovery must ask the disk rather than infer from the exception: a raised
    publication call may still have committed its replacement. ``None`` is
    distinct from ``False`` on purpose — an unreadable catalogue proves nothing,
    and treating it as a confirmed mismatch would roll a live activation back.
    """
    try:
        return target.read_bytes() == expected
    except OSError:
        return None


def _approval_snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The fields that decide whether a record may publish a catalogue."""
    return {key: payload.get(key) for key in ("status", "decisions", "approvals")}


def _require_catalogue_directory(path: Path | str, label: str) -> None:
    """Refuse to read or write through a symlinked or non-directory path.

    A checkout can carry a symlink at ``catalogue/revisions`` just as it can
    carry a journal. ``lstat`` checks the final component, so a symlink is
    refused rather than followed; a missing directory is allowed because the
    writer creates it as a real directory inside the catalogue.
    """
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"{label} is unreadable: {exc}") from None
    if not S_ISDIR(mode):
        raise ValueError(f"{label} is not a real directory; refusing to use it")


def _revision_record_path(catalogue_dir: Path | str, revision_id: str) -> Path:
    """Build a record path only from a validated revision identifier.

    The identifier is untrusted input (a CLI argument or a journal field), and
    it is joined onto ``revisions/`` before any lock or read. Reject anything
    that is not one ``rev-`` name, refuse a symlinked revisions directory, and
    refuse a path that exists as a symlink, directory or FIFO. A missing record
    is allowed through so the caller can report a normal ``KeyError``.
    """
    if not isinstance(revision_id, str) or not _REVISION_ID_RE.fullmatch(revision_id):
        raise ValueError(f"invalid revision id: {revision_id!r}")
    revisions = revisions_dir(catalogue_dir)
    _require_catalogue_directory(revisions, "catalogue revisions directory")
    record = revisions / f"{revision_id}.json"
    try:
        mode = os.lstat(record).st_mode
    except FileNotFoundError:
        return record
    except OSError as exc:
        raise ValueError(f"revision record is unreadable: {exc}") from None
    if not S_ISREG(mode):
        raise ValueError("revision record is not a regular file; refusing to use it")
    return record


def _lock_sidecar(path: Path) -> Path:
    """The file ``filelock`` opens beside ``path``."""
    return path.with_suffix(path.suffix + ".lock")


def _require_plain_lock_target(path: Path, label: str) -> None:
    """Refuse a lock sidecar that is a symlink, FIFO or directory.

    ``filelock`` opens the sidecar with ``a+b``, which follows a symlink. A
    checkout can therefore plant ``revisions/rev-…json.lock`` (or
    ``plans.json.lock``) pointing outside the catalogue and make the next
    operation create or open a foreign file. The shared locking module is left
    unchanged: this check is the catalogue boundary in front of it.
    """
    lock = _lock_sidecar(path)
    try:
        mode = os.lstat(lock).st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"{label} lock path is unreadable: {exc}") from None
    if not S_ISREG(mode):
        raise ValueError(f"{label} lock path is not a regular file; refusing to use it")


@contextmanager
def _catalogue_lock(target: Path) -> Iterator[Any]:
    """The catalogue lock, refusing a planted lock-sidecar symlink first."""
    _require_plain_lock_target(target, "catalogue")
    with _locked(target) as handle:
        yield handle


def _journal_record_path(catalogue_dir: Path | str, entry: Mapping[str, Any],
                         journal: Path) -> Path:
    """The revision record a journal names, refused unless it is a plain record.

    The journal is read from disk, so a checkout can carry one: its revision id
    is untrusted input that recovery is about to write through. Only a ``rev-``
    token is a single name inside ``revisions/``, the directory must be real
    rather than a symlink, and the record itself must not be a symlink: reading
    or replacing it would act on a file the journal points at rather than on a
    record. ``os.replace`` swaps the final directory entry rather than following
    it, so once the name is a single component a later write cannot leave
    ``revisions/``.
    """
    revision_id = entry.get("revision_id")
    refused = ValueError(
        "an interrupted activation left a journal whose revision id is not a "
        f"valid revision; inspect {journal} before activating again")
    if not isinstance(revision_id, str) or not _REVISION_ID_RE.fullmatch(revision_id):
        raise refused
    revisions = revisions_dir(catalogue_dir)
    _require_catalogue_directory(revisions, "catalogue revisions directory")
    record_path = revisions / f"{revision_id}.json"
    try:
        mode = os.lstat(record_path).st_mode
    except FileNotFoundError:
        return record_path
    except OSError:
        raise refused from None
    if not S_ISREG(mode):
        raise refused
    return record_path


def _recover_interrupted_activation(catalogue_dir: Path | str, journal: Path,
                                    target: Path, *,
                                    dry_run: bool = False) -> Optional[dict[str, Any]]:
    """Resolve a pair left half-published by a killed activation process.

    The journal records the revision id, the catalogues either side and the
    candidate digest, so the state is decided against the file rather than
    against stored bytes:

    * catalogue holds the candidate — the activation *did* commit, and the
      normal guards below would refuse it (base version already moved). Finish
      the approval record from the journal and return the completed result.
    * catalogue still holds the base — nothing was published. Restore the
      approval record and return None so this activation proceeds normally.
    * catalogue unreadable — nothing can be decided. Keep the journal and
      refuse: guessing would either roll a live activation back or bless one
      that never happened.

    A dry run never mutates: if a journal exists the preview is refused, because
    resolving it is exactly the write a preview must not perform.

    Returns the finished activation result, or None to continue.
    """
    entry = _read_journal(journal)
    if entry is None:
        return None
    if dry_run:
        raise ValueError(
            "a previous activation was interrupted and must be resolved before a "
            f"preview; run activate without --dry-run. The journal at {journal} "
            "records it and nothing has been changed")
    record_path = _journal_record_path(catalogue_dir, entry, journal)
    activated = entry.get("activated")
    previous = entry.get("previous")
    if not isinstance(activated, dict) or not isinstance(previous, dict):
        raise ValueError(
            "an interrupted activation left an unreadable journal; inspect "
            f"{journal} before activating again")
    expected = str(entry.get("active_catalogue_sha256") or activated.get("active_catalogue_sha256") or "")
    try:
        committed = bool(expected) and hashlib.sha256(target.read_bytes()).hexdigest() == expected
    except OSError:
        raise ValueError(
            "an interrupted activation cannot be resolved: the active catalogue "
            f"is unreadable. The journal at {journal} still records it") from None
    if committed:
        # Confirm the rename before claiming it. The interrupted process
        # replaced plans.json but could not sync its directory — that is exactly
        # why the journal survived. Clearing the journal and returning success
        # here would bless a catalogue a crash can still revert, leaving an
        # activated record beside the old bytes.
        try:
            sync_parent_directory(target.parent)
        except OSError as exc:
            raise OSError(
                "the interrupted activation's catalogue replacement is still not "
                f"durable: the directory sync failed ({exc}); the journal at "
                f"{journal} records it and the approval record was not republished"
            ) from exc
        _write_revision(record_path, activated)
        _journal_clear(journal)
        return {"revision_id": str(activated.get("revision_id") or ""),
                "from_version": entry.get("from_version"),
                "to_version": activated.get("applied_version"),
                "changes": entry.get("changes", 0),
                "dry_run": False, "activated": True,
                "recovered": "completed an interrupted activation"}
    # Nothing was published. Restore the approval — but only over the activation's
    # own half-write. A reviewer may have decided the revision after the
    # interruption, and their record is newer than this journal: restoring the
    # snapshot would silently discard a decision and then build the catalogue
    # from the decision the journal remembered.
    try:
        current, _ = _read_record_with_identity(record_path)
    except OSError:
        current = None
    if current is None or _approval_snapshot(current) == _approval_snapshot(activated):
        _write_revision(record_path, previous)
    _journal_clear(journal)
    return None


def _write_activation_pair(catalogue_dir: Path | str, journal: Path,
                           record_path: Path, previous: Mapping[str, Any],
                           activated: Mapping[str, Any], target: Path,
                           candidate_bytes: bytes) -> None:
    """Publish one activation: journal, record, catalogue — or recover it.

    Neither publication is atomic with the other, and either can fail *after*
    committing. The journal is written first and removed last, so the process
    can be killed at any point between the two publications and the next
    attempt can still resolve the pair; the exception paths below cover the
    failures that do return.

    Durability is part of success. ``atomic_writer`` raises
    ``AtomicWriteUncertain`` when ``plans.json`` was replaced but the directory
    entry could not be synced, so a crash could still lose the rename. Reporting
    success there would publish an activation that may not survive, so the error
    is raised: the operator re-runs once the sync succeeds, which is honest and
    retryable. The record is *not* rewritten on the way out — it and its
    projection already describe the bytes on disk, and the journal is what lets
    the next attempt tell an unconfirmed rename from a pair that never
    published. The catalogue write on a retry is idempotent (same bytes).
    """
    _journal_write(journal, {
        "revision_id": str(activated.get("revision_id") or ""),
        "base_version": previous.get("base_version"),
        "from_version": previous.get("base_version"),
        "to_version": activated.get("applied_version"),
        "changes": len(((activated.get("diff") or {}).get("changes")) or []),
        "applied_version": activated.get("applied_version"),
        "active_catalogue_sha256": activated.get("active_catalogue_sha256"),
        "previous": dict(previous),
        "activated": dict(activated),
        "started_at": now_iso(),
    })
    # Refuse to publish a record that changed between validation and here: a
    # concurrent ``approve`` could have replaced the decisions this activation
    # validated, and its write and ours take the same revision lock.
    with _revision_write_lock(record_path):
        try:
            on_disk, _ = _read_record_with_identity(record_path)
        except OSError:
            on_disk = {}
        fields = ("status", "decisions", "approvals")
        if {k: on_disk.get(k) for k in fields} != {k: previous.get(k) for k in fields}:
            _journal_clear(journal)
            raise ValueError(
                "the revision changed while it was being activated; re-read it and retry")
    record_committed = False
    try:
        _write_revision(record_path, activated)
        record_committed = True
        _write_bytes_atomic(target, candidate_bytes)
        _journal_clear(journal)
    except BaseException as error:
        state = _catalogue_holds(target, candidate_bytes)
        if state is None:
            # Unreadable: the commit state is genuinely unknown, so no decision
            # is safe. The record and projection may correctly describe a live
            # move; rolling them back on a failed read would strand the
            # catalogue. Leave everything as it is and keep the journal, which
            # is what lets a later attempt resolve the pair. This is checked
            # before the uncertainty branch on purpose: an uncertain write whose
            # result cannot be read is even less knowable.
            raise
        if state:
            # The catalogue holds the candidate. The record and projection this
            # call published already describe it, so keep them: rewriting
            # unlinks a valid projection before a replacement is known to be
            # writable, and a failure there would leave the live catalogue with
            # no record at all. Only finish a record half that never completed.
            if not record_committed:
                _write_revision(record_path, activated)
            if not isinstance(error, AtomicWriteUncertain):
                _journal_clear(journal)
            # For AtomicWriteUncertain the journal stays: the rename is not
            # durable, a crash could still undo it, and the next attempt must
            # be able to tell that from a pair that was never published.
            raise
        # The catalogue did not move, so nothing was published. Restore the
        # approval so the retry is possible. A restore that itself fails is
        # reported as a secondary cause on the original error — never silently
        # discarded — and the journal stays for the next attempt.
        try:
            _write_revision(record_path, previous)
            _journal_clear(journal)
        except BaseException as restore_error:
            raise OSError(
                f"activation failed and the approval restore also failed "
                f"({type(restore_error).__name__}: {restore_error}); the journal at "
                f"{journal} still records this activation") from restore_error
        raise


def activate(catalogue_dir: Path | str, revision_id: str, *, by: str,
             dry_run: bool = False) -> dict[str, Any]:
    """Promote a revision to the active catalogue.

    Refuses unless the revision validated cleanly and every blocking change has a
    decision. Archives the outgoing catalogue under ``history/`` first.

    Validation and the candidate build both start from the catalogue on disk,
    and the disk version must still match the revision's base: decisions
    recorded against an older catalogue never apply to a newer one.
    """
    _require_catalogue_directory(revisions_dir(catalogue_dir),
                                 "catalogue revisions directory")
    _require_catalogue_directory(revision_status_dir(catalogue_dir),
                                 "catalogue revision-status directory")
    _require_catalogue_directory(history_dir(catalogue_dir),
                                 "catalogue history directory")
    revision_path = _revision_record_path(catalogue_dir, revision_id)
    target = Path(catalogue_dir) / "plans.json"
    journal = _journal_path(catalogue_dir)
    # Lock order is catalogue first, then the revision: every path that needs
    # both must agree, or a retry of A (holding A's revision lock, waiting for
    # the catalogue) and an activation of B (holding the catalogue, reaching for
    # A during recovery) deadlock. The revision lock is still held from the
    # authoritative read through both publications, so a concurrent ``approve``
    # cannot load the activated record and write it back as ``approved``.
    # The initial load is deliberately absent: recovery must validate the
    # journal-named record first, and the authoritative read happens after
    # recovery has resolved any half-published pair.
    with _catalogue_lock(target):
        with _revision_write_lock(revision_path):
            recovered = _recover_interrupted_activation(catalogue_dir, journal, target,
                                                        dry_run=dry_run)
            if recovered is not None:
                if recovered.get("revision_id") != revision_id:
                    raise ValueError(
                        "a previous activation of "
                        f"{recovered.get('revision_id')} was interrupted and has now been "
                        f"completed; {revision_id} was not activated. Re-run the "
                        f"activation of {revision_id}")
                return recovered
            raw_bytes, raw = _read_raw(target)
            # Re-read after recovery: it may have restored a rolled-back record.
            revision = load_revision(catalogue_dir, revision_id)
            active = mem.load_plan_catalogue(raw)
            problems = activation_problems(revision, active, catalogue_dir, raw_bytes=raw_bytes)
            if problems:
                raise ValueError("revision cannot be activated: " + "; ".join(problems[:6]))
            candidate = build_candidate(raw, revision.get("observations") or [], revision.get("diff") or {},
                                        revision.get("decisions") or {},
                                        version=str(revision.get("proposed_version")))
            mem.load_plan_catalogue(candidate)  # last gate: the loader accepts it
            # Serialise once, to the exact bytes that will be on disk. Predicting
            # the digest from a separate ``json.dumps`` is wrong on Windows,
            # where text mode translates every newline, and a digest describing
            # bytes other than the published file is worse than no digest.
            candidate_bytes = serialised_bytes(candidate)
            if len(candidate_bytes) > sources_mod.SOURCE_MAX_BYTES:
                raise ValueError(f"candidate exceeds the {sources_mod.SOURCE_MAX_BYTES}-byte archive limit")
            result = {"revision_id": revision_id, "from_version": raw.get("catalogue_version"),
                      "to_version": candidate.get("catalogue_version"),
                      "changes": len((revision.get("diff") or {}).get("changes") or []),
                      "dry_run": bool(dry_run), "activated": False}
            if dry_run:
                result["candidate"] = candidate
                return result
            # Prepared before anything is replaced: a directory the process does
            # not own must fail here, while the catalogue is still untouched,
            # rather than after the archive and the swap.
            _ensure_observer_access(catalogue_dir)
            archive = _ensure_archive(history_dir(catalogue_dir),
                                      str(raw.get("catalogue_version") or "unknown"), raw_bytes)
            record_path = revisions_dir(catalogue_dir) / f"{revision_id}.json"
            activated = {**revision, "status": "activated",
                         "applied_version": candidate.get("catalogue_version"),
                         "active_catalogue_sha256": hashlib.sha256(candidate_bytes).hexdigest(),
                         "activated_at": now_iso(), "activated_by": by,
                         "history": [*(revision.get("history") or []),
                                     {"action": "activated", "at": now_iso(), "by": by,
                                      "version": candidate.get("catalogue_version")}]}
            _write_activation_pair(catalogue_dir, journal, record_path, revision,
                                    activated, target, candidate_bytes)
            # Verified inside the store lock, against the file the catalogue
            # loader will read, so an external writer cannot slip different
            # bytes in unnoticed while the pair is being confirmed.
            active_catalogue_sha256 = hashlib.sha256(target.read_bytes()).hexdigest()
    if active_catalogue_sha256 != activated["active_catalogue_sha256"]:
        # The published catalogue differs from the bytes the record describes.
        # Refuse rather than leave a record whose digest names something else.
        raise ValueError("activated catalogue bytes differ from the recorded digest")
    revision = activated
    result.update({"activated": True, "archive": str(archive)})
    return result


def reconcile(catalogue_dir: Path | str, revision_id: str, *, base_version: str,
              source_ref: str, source_commit: str, merged_by: str,
              merged_at: str, expected_catalogue_sha256: str,
              changes: list[Mapping[str, Any]], note: str = "") -> dict[str, Any]:
    if not re.fullmatch(r"rev-[A-Za-z0-9._-]{1,100}", revision_id):
        raise ValueError("reconciliation revision id is invalid")
    if not re.fullmatch(r"https://github\.com/WolfMark-Ltd/spendsense/pull/[1-9][0-9]*", source_ref):
        raise ValueError("source reference must be a SpendSense pull request URL")
    if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("source commit must be a full lowercase Git SHA")
    if not str(merged_by or "").strip():
        raise ValueError("reconciliation needs the recorded merge actor")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_catalogue_sha256):
        raise ValueError("expected catalogue SHA-256 must be a full lowercase digest")
    try:
        parsed_approval = datetime.fromisoformat(merged_at.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("merge timestamp must be an ISO-8601 datetime") from exc
    if parsed_approval.tzinfo is None:
        raise ValueError("merge timestamp must include a timezone")
    if not changes:
        raise ValueError("reconciliation needs at least one documented change")
    normalized = []
    seen = set()
    for change in changes:
        if not isinstance(change, Mapping):
            raise ValueError("reconciliation change entries must be mappings")
        item = dict(change)
        raw_key = item.get("key")
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ValueError("reconciliation change keys must be non-empty strings")
        key = raw_key.strip()
        item["key"] = key
        evidence = item.get("evidence") or {}
        if not key or key in seen:
            raise ValueError("reconciliation change keys must be present and unique")
        required_review_fields = ("family", "plan_id", "action", "summary")
        if any(not isinstance(item.get(field), str) or not item[field].strip()
               for field in required_review_fields):
            raise ValueError(f"{key}: family, plan id, action and summary are required for review")
        if item.get("materiality") not in ("material", "ambiguous", "review", "cosmetic"):
            raise ValueError(f"{key}: materiality is invalid")
        if not isinstance(evidence, Mapping):
            raise ValueError(f"{key}: source evidence must be an object")
        if not evidence.get("source_id") or not str(evidence.get("url") or "").startswith("https://"):
            raise ValueError(f"{key}: source id and HTTPS evidence URL are required")
        seen.add(key)
        item["evidence"] = evidence
        normalized.append(item)
    counts = {value: sum(1 for item in normalized if item.get("materiality") == value)
              for value in ("material", "ambiguous", "review", "cosmetic")}
    blocking = [item["key"] for item in normalized
                if item["materiality"] in ("material", "ambiguous")]
    target = Path(catalogue_dir) / "plans.json"
    with _catalogue_lock(target):
        raw_bytes, raw = _read_raw(target)
        active = mem.load_plan_catalogue(raw)
        active_version = str(active.get("catalogue_version") or "")
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if digest != expected_catalogue_sha256:
            raise ValueError("active catalogue SHA-256 changed since provenance review")
        if active_version == base_version:
            raise ValueError("reconciled version must differ from its archived base")
        base_path = history_dir(catalogue_dir) / f"plans-{base_version}.json"
        try:
            _, base_raw = _read_raw(base_path, archive=True)
        except FileNotFoundError:
            raise ValueError(f"base catalogue archive is missing: plans-{base_version}.json") from None
        base_catalogue = mem.load_plan_catalogue(base_raw)
        if base_catalogue.get("catalogue_version") != base_version:
            raise ValueError("base archive does not contain the requested catalogue version")
        revision_path = revisions_dir(catalogue_dir) / f"{revision_id}.json"
        if revision_path.exists():
            raise ValueError(f"reconciliation revision already exists: {revision_id}")
        archive = _ensure_archive(history_dir(catalogue_dir), active_version, raw_bytes)
        reconciled_at = now_iso()
        record = {
            "revision_id": revision_id,
            "created_at": reconciled_at,
            "status": "reconciled",
            "note": note,
            "base_version": base_version,
            "proposed_version": active_version,
            "applied_version": active_version,
            "active_catalogue_sha256": digest,
            "sources": [],
            "observations": [],
            "corrections": [],
            "diff": {"changes": normalized, "counts": counts,
                     "blocking": blocking, "requires_owner": True},
            "decisions": {},
            "approvals": [],
            "validation": {"ok": True, "problems": [],
                           "method": "catalogue loader and exact active-file SHA-256; approval pending"},
            "reconciliation": {"kind": "github_merge_provenance", "source_ref": source_ref,
                               "source_commit": source_commit,
                               "merged_by": merged_by,
                               "merged_at": merged_at,
                               "review_decision": None,
                               "active_catalogue_sha256": digest},
            "history": [
                {"action": "source_merged", "at": merged_at,
                 "by": merged_by, "reference": source_ref,
                 "commit": source_commit},
                {"action": "reconciled", "at": reconciled_at,
                 "catalogue_sha256": digest},
            ],
        }
        _write_revision(revision_path, record)
    return {"revision_id": revision_id, "version": active_version,
            "catalogue_sha256": digest, "archive": str(archive),
            "reconciled": True, "approval_required": True}


def _approved_record(revision: Mapping[str, Any], version: str, digest: str) -> bool:
    """Whether one revision record is explicit, hash-bound approval of ``version``.

    This is the single definition used by both publication and ancestry: status
    activated or reconciled, the applied version, the exact catalogue SHA-256, a
    clean validation, a named complete approval, decided blocking changes, and
    the matching history/provenance entries. A record that agrees on version but
    not on bytes is not evidence.
    """
    status = str(revision.get("status") or "")
    if status not in ("activated", "reconciled"):
        return False
    if revision.get("proposed_version") != version or revision.get("applied_version") != version:
        return False
    if revision.get("active_catalogue_sha256") != digest:
        return False
    if not (revision.get("validation") or {}).get("ok"):
        return False
    approvals = revision.get("approvals") or []
    named_complete = [item for item in approvals
                      if isinstance(item, Mapping)
                      and item.get("complete") is True
                      and isinstance(item.get("by"), str)
                      and item["by"].strip()]
    if not named_complete:
        return False
    decisions = revision.get("decisions") or {}
    blocking = (revision.get("diff") or {}).get("blocking") or []
    if any(decisions.get(key) not in ("accept", "reject") for key in blocking):
        return False
    history = revision.get("history") or []
    if status == "activated":
        if not any(item.get("action") == "activated" and item.get("version") == version
                   for item in history):
            return False
    else:
        provenance = revision.get("reconciliation") or {}
        change_keys = {str(item.get("key") or "")
                       for item in (revision.get("diff") or {}).get("changes") or []}
        if (provenance.get("kind") != "github_merge_provenance"
                or not str(provenance.get("source_ref") or "").startswith(
                    "https://github.com/WolfMark-Ltd/spendsense/pull/")
                or not re.fullmatch(r"[0-9a-f]{40}", str(provenance.get("source_commit") or ""))
                or provenance.get("active_catalogue_sha256") != digest
                or any(decisions.get(key) != "accept" for key in change_keys)
                or not any(item.get("action") == "reconciled" for item in history)
                or not any(item.get("kind") == "owner_review"
                           and item.get("complete") is True
                           and isinstance(item.get("by"), str)
                           and item["by"].strip() for item in named_complete)):
            return False
    return True


def ancestry_evidence(catalogue_dir: Path | str, *,
                      raw_bytes: Optional[bytes] = None) -> dict[str, Any]:
    """Explicit, hash-bound approval of the catalogue a revision builds on.

    Zero matching records is ``unapproved``; two or more is ``ambiguous`` and is
    never resolved by picking one. Activating a later revision is allowed only
    from ``approved``: a revision's own approval must not launder the ancestry
    it was staged against.
    """
    target = Path(catalogue_dir) / "plans.json"
    data = raw_bytes if raw_bytes is not None else target.read_bytes()
    raw = json.loads(data.decode("utf-8-sig"))
    version = str(raw.get("catalogue_version") or "")
    digest = hashlib.sha256(data).hexdigest()
    matches = []
    for revision in list_revisions(catalogue_dir):
        if not _approved_record(revision, version, digest):
            continue
        approvals = revision.get("approvals") or []
        named = [item for item in approvals
                 if isinstance(item, Mapping) and item.get("complete") is True
                 and isinstance(item.get("by"), str) and item["by"].strip()]
        matches.append({
            "revision_id": revision.get("revision_id"),
            "status": revision.get("status"),
            "approved_by": named[-1].get("by") if named else None,
            "approved_at": named[-1].get("at") if named else None,
            "active_catalogue_sha256": digest,
        })
    state = ("approved" if len(matches) == 1 else
             "ambiguous" if len(matches) > 1 else "unapproved")
    return {"state": state, "catalogue_version": version, "catalogue_sha256": digest,
            "matches": matches}


def publishable_revision(catalogue_dir: Path | str) -> dict[str, Any]:
    target = Path(catalogue_dir) / "plans.json"
    raw_bytes, raw = _read_raw(target)
    active = mem.load_plan_catalogue(raw)
    active_version = str(active.get("catalogue_version") or "")
    digest = hashlib.sha256(raw_bytes).hexdigest()
    matches = [revision for revision in list_revisions(catalogue_dir)
               if _approved_record(revision, active_version, digest)]
    if len(matches) != 1:
        raise ValueError(f"active catalogue {active_version or 'unknown'} has {len(matches)} unique approved revision records")
    return matches[0]


def publishable_changes(revision: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Changes a subscription-news bridge may publish.

    A change must be ``material`` *and* explicitly accepted. Rejected material
    changes preserve the old catalogue value, so publishing them would announce
    something that was not applied. A verification-only re-read is
    ``verification_refreshed`` with ``cosmetic`` materiality and is excluded by
    construction, so it can never become a subscription event.
    """
    decisions = revision.get("decisions") or {}
    return [dict(change) for change in (revision.get("diff") or {}).get("changes") or []
            if change.get("materiality") == "material"
            and str(decisions.get(change.get("key"), "")).lower() == "accept"]

def rollback(catalogue_dir: Path | str, version: str, *, by: str, dry_run: bool = False,
             reason: str = "") -> dict[str, Any]:
    """Restore an archived catalogue version as the active one."""
    _require_catalogue_directory(revisions_dir(catalogue_dir),
                                 "catalogue revisions directory")
    _require_catalogue_directory(revision_status_dir(catalogue_dir),
                                 "catalogue revision-status directory")
    _require_catalogue_directory(history_dir(catalogue_dir),
                                 "catalogue history directory")
    source = history_dir(catalogue_dir) / f"plans-{version}.json"
    try:
        restored_bytes, restored_raw = _read_raw(source, archive=True)
    except FileNotFoundError:
        raise KeyError(f"no archived catalogue for version {version}") from None
    restored = mem.load_plan_catalogue(restored_raw)
    target = Path(catalogue_dir) / "plans.json"
    # Same protection as activation: the current-catalogue read, the archive
    # guard and the restore run as one locked cycle.
    with _catalogue_lock(target):
        # A pending activation may already have replaced plans.json. Archiving
        # those bytes and restoring an older version would leave an activated
        # record whose catalogue is no longer reachable by rollback, so the pair
        # is resolved first and the operator re-runs with the outcome known.
        pending = _recover_interrupted_activation(catalogue_dir, _journal_path(catalogue_dir),
                                                  target)
        if pending is not None:
            raise ValueError(
                "an interrupted activation was completed before this rollback; "
                "re-run the rollback against the resolved catalogue")
        current_bytes, current_raw = _read_raw(target)
        current = mem.load_plan_catalogue(current_raw)
        record = {
            "revision_id": f"rev-rollback-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
            "created_at": now_iso(), "status": "rollback", "note": reason or f"restore {version}",
            "base_version": current.get("catalogue_version"), "proposed_version": restored.get("catalogue_version"),
            "sources": [], "observations": [], "diff": {"changes": [], "counts": {}, "blocking": []},
            "decisions": {}, "approvals": [{"by": by, "at": now_iso(), "note": reason, "complete": True,
                                            "outstanding": []}],
            "applied_version": None, "history": [{"action": "rollback", "at": now_iso(), "by": by,
                                                  "from": current.get("catalogue_version"), "to": version}],
        }
        result = {"from_version": current.get("catalogue_version"), "to_version": restored.get("catalogue_version"),
                  "dry_run": bool(dry_run), "rolled_back": False, "revision_id": record["revision_id"]}
        if dry_run:
            return result
        # Prepared before anything is replaced, under the same lock: a status
        # directory this process cannot create or chmod must fail while the
        # catalogue is still untouched, not after the archive and the swap,
        # where it would leave a rolled-back catalogue with no record.
        _ensure_observer_access(catalogue_dir)
        _ensure_archive(history_dir(catalogue_dir),
                        str(current.get("catalogue_version") or "unknown"), current_bytes)
        _write_bytes_atomic(target, restored_bytes)
    record["applied_version"] = restored.get("catalogue_version")
    _write_revision(revisions_dir(catalogue_dir) / f"{record['revision_id']}.json", record)
    result["rolled_back"] = True
    return result


def status(catalogue_dir: Path | str) -> dict[str, Any]:
    active = _load_active(catalogue_dir)
    revisions = list_revisions(catalogue_dir)
    archived = sorted(p.name for p in history_dir(catalogue_dir).glob("plans-*.json"))
    return {
        "active_version": active.get("catalogue_version"),
        "plans": len(active.get("plans") or []),
        "families": len({p["provider_family"] for p in active.get("plans") or []}),
        "archived": archived,
        "revisions": [{"revision_id": r.get("revision_id"), "status": r.get("status"),
                       "created_at": r.get("created_at"),
                       "requires": r.get("requires") or [],
                       "applied_version": r.get("applied_version"),
                       "active_catalogue_sha256": r.get("active_catalogue_sha256"),
                       "changes": len((r.get("diff") or {}).get("changes") or []),
                       "blocking": len((r.get("diff") or {}).get("blocking") or [])}
                      for r in revisions],
    }

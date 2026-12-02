"""Explicit-approval fixtures for activation tests.

Activation requires explicit, hash-bound approval of the catalogue a revision
builds on. Tests copy a catalogue with no revision history, so this helper
writes one synthetic ``activated`` record whose digest matches the copied bytes.
It is test data only: production records are written by ``approve()`` and
``activate()``, never by a fixture.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

AT = "2026-01-01T00:00:00+00:00"
BY = "fixture-owner"


def seed_approved_ancestry(catalogue_dir: Path | str) -> dict:
    """Record explicit approval of the catalogue currently on disk."""
    root = Path(catalogue_dir)
    data = (root / "plans.json").read_bytes()
    version = str(json.loads(data.decode("utf-8-sig"))["catalogue_version"])
    digest = hashlib.sha256(data).hexdigest()
    record = {
        "revision_id": "rev-fixture-ancestry",
        "created_at": AT,
        "status": "activated",
        "note": "test fixture: explicit approval of the copied catalogue",
        "base_version": version,
        "proposed_version": version,
        "applied_version": version,
        "active_catalogue_sha256": digest,
        "sources": [],
        "observations": [],
        "corrections": [],
        "diff": {"changes": [], "counts": {}, "blocking": [], "requires_owner": False},
        "decisions": {},
        "approvals": [{"by": BY, "at": AT, "note": "fixture", "kind": "owner_review",
                       "complete": True, "outstanding": []}],
        "validation": {"ok": True, "problems": [], "method": "test fixture"},
        "history": [{"action": "activated", "at": AT, "by": BY, "version": version}],
    }
    revisions = root / "revisions"
    revisions.mkdir(parents=True, exist_ok=True)
    (revisions / "rev-fixture-ancestry.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return record

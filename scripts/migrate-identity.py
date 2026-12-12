#!/usr/bin/env python3
"""Copy backend plugin data from the legacy identity to the current one.

SpendSense was unified under the plugin id ``spendsense`` (WP70). Releases
before that stored backend data under ``plugin-data/spend-sense/``; current
releases read ``plugin-data/spendsense/``. This helper performs the copy for
one Hermes home (`<home>/plugin-data/<name>/`):

* dry-run by default — prints what would happen and changes nothing;
* `--apply` copies every file (never moves or deletes the legacy copy, so
  rollback is simply reinstalling the old release);
* refuses when the destination already holds files — an accidental
  overwrite or a second run can never clobber live data;
* verifies each copied file by SHA-256 and, for SQLite stores, by
  `PRAGMA quick_check` plus per-table row counts against the source;
* on POSIX creates migrated directories owner-only (0700) and copied
  files owner-only (0600), matching the store's own permissions; on
  Windows permissions are left to ACLs and copies proceed unchanged.

Preconditions (also in docs/quickstart.md): stop the backend serving this
profile first so `usage.db` and its WAL sidecars are consistent, and make
the cold backup the release docs describe before applying. This script
does not stop processes, restart services, or touch plugin code folders.

    python3 scripts/migrate-identity.py --home ~/.hermes           # dry-run
    python3 scripts/migrate-identity.py --home ~/.hermes --apply
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sqlite3
import sys
from pathlib import Path

LEGACY_NAME = "spend-sense"
CURRENT_NAME = "spendsense"

_POSIX = os.name != "nt"


def _mkdir_owner_only(path: Path, *, root: Path) -> None:
    """Create ``path`` (under ``root``) and, on POSIX, force every directory
    from ``root`` down to it to owner-only 0700 — including a pre-existing
    empty destination, which `mkdir(mode=...)` alone would leave as-is.
    Windows has no POSIX mode bits; ACLs apply and this is a plain mkdir."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not _POSIX:
        return
    current = root
    os.chmod(current, 0o700)
    for part in path.relative_to(root).parts:
        current = current / part
        os.chmod(current, 0o700)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sqlite_fingerprint(path: Path) -> dict[str, int] | None:
    """quick_check plus per-table row counts, or None when not readable."""
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
        if not row or row[0] != "ok":
            return None
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        counts: dict[str, int] = {}
        for table in tables:
            counts[table] = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        return counts
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def plan(home: Path) -> tuple[Path, Path, list[Path]]:
    """Resolve source/destination and refuse unsafe states.

    Raises SystemExit with an actionable message on any refusal.
    """
    source = home / "plugin-data" / LEGACY_NAME
    destination = home / "plugin-data" / CURRENT_NAME
    if not source.is_dir() or not any(source.iterdir()):
        raise SystemExit(
            f"nothing to migrate: {source} is missing or empty. "
            "If this profile never ran a spend-sense release, there is nothing to do."
        )
    if destination.exists() and any(destination.iterdir()):
        raise SystemExit(
            f"refusing to overwrite: {destination} already holds data. "
            "Stop, back up both directories, and reconcile by hand — this helper "
            "never merges into or replaces existing data."
        )
    files = sorted(p for p in source.rglob("*") if p.is_file())
    return source, destination, files


def migrate(home: Path, apply: bool, out) -> int:
    source, destination, files = plan(home)
    out.write(f"source:      {source}\n")
    out.write(f"destination: {destination}\n")
    out.write(f"files:       {len(files)}\n")
    for path in files:
        out.write(f"  {path.relative_to(source)}\n")
    if not apply:
        out.write("\ndry-run: nothing copied. Re-run with --apply when the backend is stopped "
                  "and the cold backup is verified.\n")
        return 0

    _mkdir_owner_only(destination, root=destination)
    for path in files:
        target = destination / path.relative_to(source)
        _mkdir_owner_only(target.parent, root=destination)
        shutil.copy2(path, target)
        if _POSIX:
            # copy2 preserves the source mode; pinning 0600 matches the
            # store's own _secure_paths and heals any looser legacy mode.
            os.chmod(target, 0o600)

    failures = []
    for path in files:
        target = destination / path.relative_to(source)
        if _sha256(path) != _sha256(target):
            failures.append(f"hash mismatch after copy: {path.relative_to(source)}")
    for path in files:
        if path.suffix not in (".db", ".sqlite", ".sqlite3"):
            continue
        target = destination / path.relative_to(source)
        source_counts = _sqlite_fingerprint(path)
        target_counts = _sqlite_fingerprint(target)
        if source_counts is None or target_counts is None or source_counts != target_counts:
            failures.append(
                f"sqlite verification failed for {path.relative_to(source)}: "
                f"source={source_counts} destination={target_counts}"
            )
    if failures:
        for failure in failures:
            out.write(f"ERROR: {failure}\n")
        out.write("The legacy copy is untouched. Do not enable the new plugin against this "
                  "destination; delete the destination directory and retry after fixing the cause.\n")
        return 1

    out.write("\ncopy complete and verified. The legacy directory is retained for rollback.\n")
    out.write("Next: install/enable the spendsense release (never run it alongside the old "
              "spend-sense plugin), then confirm history in the UI.\n")
    out.write("Rollback returns both stores to their pre-migration state: preserve this "
              "spendsense directory (and take a fresh cold Desktop backup) before rolling "
              "back — records made under spendsense after migration stay only in the "
              "preserved copy and are not carried back automatically.\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", required=True, help="Hermes home for the profile (contains plugin-data/)")
    parser.add_argument("--apply", action="store_true", help="perform the copy (default is dry-run)")
    args = parser.parse_args(argv)
    return migrate(Path(args.home).expanduser(), args.apply, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main())

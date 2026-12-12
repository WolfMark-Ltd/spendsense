#!/usr/bin/env python3
"""Catalogue maintenance: check sources, stage a revision, review, approve, activate.

Nothing here schedules itself, and no command except ``activate``/``rollback``
writes the active catalogue. Personal fee overrides live in ``memberships.json``
and are never read or written by this tool.

    # Compare the approved catalogue with what the sources currently say
    python3 scripts/catalogue-maintain.py --fixtures test/fixtures/catalogue/demo-change check

    # Stage it (writes catalogue/revisions/<id>.json, active file untouched)
    python3 scripts/catalogue-maintain.py --fixtures … stage --note "October price review"

    # Read the diff, then decide every blocking change
    python3 scripts/catalogue-maintain.py review rev-…
    python3 scripts/catalogue-maintain.py approve rev-… --by mark \
        --accept price_changed:opencode-go.go --reject plan_removed:commandcode.team-pro

    # Promote, or roll back a version. Activation needs an approved revision
    # (a complete named approval) and an explicitly approved base catalogue.
    python3 scripts/catalogue-maintain.py activate rev-… --by mark [--dry-run]
    python3 scripts/catalogue-maintain.py rollback 2026-10-30.3 --by mark [--dry-run]

    # Publish approval projections for records written before they existed.
    # Run as the user that can read the revision records; --check reports first.
    python3 scripts/catalogue-maintain.py status-backfill [--check]

    # After an activation that adds a plan, rebuild the source register and
    # commit it with plans.json:
    python3 scripts/register-sources.py --write

Without ``--fixtures`` the sources are fetched over the network; a source the
register marks ``not_fetched`` is skipped and reported, never guessed at.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wolfmark_ledger import catalogue_revisions as revisions  # noqa: E402
from wolfmark_ledger import catalogue_sources as sources  # noqa: E402
from wolfmark_ledger import membership as mem  # noqa: E402
from wolfmark_ledger import terminal_text  # noqa: E402
from wolfmark_ledger.filelock import LockUnavailable  # noqa: E402

# Keys, summaries and notes can carry text parsed from a vendor page.
safe = terminal_text.escape_controls


def _catalogue_dir(args) -> Path:
    return Path(args.catalogue_dir) if args.catalogue_dir else ROOT / "catalogue"


def _observe(args) -> tuple[list[dict], list[dict], dict]:
    register = sources.load_sources(Path(args.sources) if args.sources else None)
    snapshots, observations = [], []
    for source in register.get("sources", []):
        if args.family and str(source.get("family")) != args.family:
            continue
        if str(source.get("adapter")) == "manual":
            continue
        snapshot = sources.fetch(source, offline_dir=args.fixtures)
        snapshots.append(snapshot)
        observations.append(sources.observe(snapshot, source))
    return snapshots, observations, register


def _print_diff(report: dict) -> None:
    counts = report.get("counts") or {}
    print(f"{len(report.get('changes') or [])} change(s): "
          f"{counts.get('material', 0)} material, {counts.get('ambiguous', 0)} ambiguous, "
          f"{counts.get('review', 0)} review, {counts.get('cosmetic', 0)} cosmetic")
    for change in report.get("changes") or []:
        mark = {"material": "!", "ambiguous": "?", "review": "+", "cosmetic": "·"}.get(change["materiality"], "-")
        print(f"  [{mark}] {safe(change['key']):<48} {safe(change['summary'])}")
    if report.get("blocking"):
        print(f"\n{len(report['blocking'])} blocking change(s) need a recorded decision:")
        for key in report["blocking"]:
            print(f"  - {safe(key)}")
    else:
        print("\nNothing blocking: only additions or cosmetic changes.")


def require_tokens(entries: list[str]) -> list[str]:
    """Split repeated/comma-separated --requires values, rejecting blanks."""
    raw = [part for entry in entries for part in entry.split(",")]
    if any(not part.strip() for part in raw):
        raise ValueError("--requires contains a blank revision id")
    return [part.strip() for part in raw]


def state_value(text: str):
    """Type a --require-state value the way the catalogue stores it.

    Numbers and booleans are JSON scalars; anything else stays text. Lists and
    objects are refused because a field requirement is a single value.
    """
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if isinstance(parsed, (list, dict)):
        raise ValueError("a required field value must be a scalar")
    return parsed


def main(argv: list[str] | None = None) -> int:
    # Everything this command prints is filtered, so a control character in a
    # message not escaped field by field still never reaches the terminal.
    stdout, stderr = sys.stdout, sys.stderr
    sys.stdout = terminal_text.EscapingWriter(stdout)
    sys.stderr = terminal_text.EscapingWriter(stderr)
    try:
        return _main(argv)
    finally:
        sys.stdout, sys.stderr = stdout, stderr


def _main(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--catalogue-dir", help="catalogue directory (default: ./catalogue)")
    parser.add_argument("--fixtures", help="read source snapshots from this directory instead of the network")
    parser.add_argument("--sources", help="path to sources.json")
    parser.add_argument("--family", help="restrict the check to one family")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    sub = parser.add_subparsers(dest="command", required=True)

    check_p = sub.add_parser("check", help="fetch, observe and diff; writes nothing")
    check_p.add_argument("--out", help="also write the JSON payload to this path (used by the timer)")
    stage_p = sub.add_parser("stage", help="write a staged revision; active catalogue untouched")
    stage_p.add_argument("--note", default="")
    stage_p.add_argument("--corrections", help="JSON file of authored corrections "
                                              "(catalogue/corrections/*.json)")
    stage_p.add_argument("--with-observations", action="store_true",
                         help="with --corrections, also include the live source diff")
    stage_p.add_argument("--version", help="proposed version (default: next counter)")
    stage_p.add_argument("--requires", action="append", default=[], metavar="REVISION_ID",
                         help="a revision that must be activated before this one (repeatable or comma-separated)")
    stage_p.add_argument("--require-decision", action="append", default=[], metavar="REVISION_ID:KEY",
                         help="a decision the required revision must have accepted")
    stage_p.add_argument("--require-state", action="append", default=[], metavar="PLAN_ID:FIELD=VALUE",
                         help="a plan field the active catalogue must hold, e.g. "
                              "commandcode.provider:verification.status=retired")
    sub.add_parser("status", help="active version, revisions and archives")

    review_p = sub.add_parser("review", help="print a revision's diff")
    review_p.add_argument("revision_id")

    validate_p = sub.add_parser("validate", help="run the activation checks")
    validate_p.add_argument("revision_id")

    approve_p = sub.add_parser("approve", help="record decisions for a revision")
    approve_p.add_argument("revision_id")
    approve_p.add_argument("--by", required=True)
    approve_p.add_argument("--accept", action="append", default=[], metavar="KEY")
    approve_p.add_argument("--reject", action="append", default=[], metavar="KEY")
    approve_p.add_argument("--note", default="")

    activate_p = sub.add_parser("activate", help="promote an approved revision")
    activate_p.add_argument("revision_id")
    activate_p.add_argument("--by", required=True)
    activate_p.add_argument("--dry-run", action="store_true")

    rollback_p = sub.add_parser("rollback", help="restore an archived version")
    rollback_p.add_argument("version")
    rollback_p.add_argument("--by", required=True)
    rollback_p.add_argument("--reason", default="")
    rollback_p.add_argument("--dry-run", action="store_true")

    reconcile_p = sub.add_parser("reconcile", help="record merged catalogue provenance without granting approval")
    reconcile_p.add_argument("revision_id")
    reconcile_p.add_argument("--base-version", required=True)
    reconcile_p.add_argument("--source-ref", required=True)
    reconcile_p.add_argument("--source-commit", required=True)
    reconcile_p.add_argument("--merged-by", required=True)
    reconcile_p.add_argument("--merged-at", required=True)
    reconcile_p.add_argument("--expected-catalogue-sha256", required=True)
    reconcile_p.add_argument("--changes", type=Path, required=True)
    reconcile_p.add_argument("--note", default="")

    backfill_p = sub.add_parser(
        "status-backfill",
        help="publish approval projections for revision records that predate them")
    backfill_p.add_argument("--check", action="store_true",
                            help="report what would change without writing")

    args = parser.parse_args(argv)
    cdir = _catalogue_dir(args)

    if args.command == "status-backfill":
        result = revisions.backfill_revision_status(cdir, check=args.check)
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            for failure in result["failures"]:
                print(f"  FAIL {failure}", file=sys.stderr)
            changed = result["would_write"] if args.check else result["written"]
            print(f"records={result['records']} "
                  f"{'would-write' if args.check else 'written'}={changed} "
                  f"unchanged={result['unchanged']} failed={result['failed']}")
        return 1 if result["failed"] else 0

    active = mem.load_plan_catalogue(cdir / "plans.json")

    if args.command == "check":
        snapshots, observations, register = _observe(args)
        report = revisions.diff_report(observations, active)
        payload = {"active_version": active.get("catalogue_version"),
                   "sources_read": len(snapshots), "observations": observations, "diff": report,
                   "register_error": register.get("error", "")}
        if args.out:
            target = Path(args.out)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8", newline="\n")
        if args.json:
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(f"active catalogue {active.get('catalogue_version')} · "
                  f"{len(snapshots)} source(s) read from "
                  f"{'fixtures ' + args.fixtures if args.fixtures else 'the network'}\n")
            for observed in observations:
                state = "usable" if observed.get("usable") else "not usable"
                print(f"  {safe(observed.get('source_id'))}: {len(observed.get('plans') or [])} plan(s), {state}")
                for note in observed.get("notes") or []:
                    print(f"    · {safe(note)}")
            print()
            _print_diff(report)
        return 0

    if args.command == "stage":
        corrections = []
        if args.corrections and not args.with_observations:
            # A corrections revision is about authored judgments; the source
            # observations belong in their own revision so each is reviewable.
            snapshots, observations = [], []
        else:
            snapshots, observations, _ = _observe(args)
        if args.corrections:
            payload = json.loads(Path(args.corrections).read_text(encoding="utf-8"))
            corrections = list(payload.get("corrections") or [])
        if not any(o.get("usable") for o in observations) and not corrections:
            print("No usable observation and no corrections: nothing to stage.", file=sys.stderr)
            return 2
        try:
            required = require_tokens(args.requires)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        preconditions = []
        for entry in args.require_decision:
            revision_ref, sep, key = entry.partition(":")
            if not sep or not revision_ref.strip() or not key.strip():
                print(f"--require-decision expects REVISION_ID:KEY, got {entry!r}", file=sys.stderr)
                return 2
            preconditions.append({"kind": "decision", "revision_id": revision_ref.strip(),
                                  "key": key.strip()})
        for entry in args.require_state:
            plan_id, sep, rest = entry.partition(":")
            field, sep2, value = rest.partition("=")
            if not sep or not sep2 or not plan_id.strip() or not field.strip():
                print(f"--require-state expects PLAN_ID:FIELD=VALUE, got {entry!r}", file=sys.stderr)
                return 2
            try:
                typed = state_value(value)
            except ValueError as exc:
                print(f"--require-state {entry!r}: {exc}", file=sys.stderr)
                return 2
            preconditions.append({"kind": "plan_field", "plan_id": plan_id.strip(),
                                  "field": field.strip(), "value": typed})
        revision = revisions.stage(cdir, active, observations, snapshots, note=args.note,
                                   version=args.version, corrections=corrections,
                                   requires=required, preconditions=preconditions)
        if args.json:
            print(json.dumps(revisions.review(revision), indent=2, default=str))
        else:
            print(f"staged {revision['revision_id']} "
                  f"({revision['base_version']} → {revision['proposed_version']}); active catalogue unchanged\n")
            _print_diff(revision["diff"])
        return 0

    if args.command == "status":
        print(json.dumps(revisions.status(cdir), indent=2, default=str))
        return 0

    if args.command == "review":
        revision = revisions.load_revision(cdir, args.revision_id)
        payload = revisions.review(revision)
        if args.json:
            print(json.dumps(payload, indent=2, default=str))
            return 0
        print(f"{safe(payload['revision_id'])} · {safe(payload['status'])} · "
              f"{safe(payload['base_version'])} → {safe(payload['proposed_version'])}")
        if payload.get("requires"):
            print("requires: " + ", ".join(safe(r) for r in payload["requires"]) + " (activated first)")
        for requirement in payload.get("preconditions") or []:
            if requirement["kind"] == "decision":
                print(f"  needs {safe(requirement['revision_id'])} to accept {safe(requirement['key'])}")
            else:
                print(f"  needs {safe(requirement['plan_id'])}.{safe(requirement['field'])}"
                      f" = {safe(repr(requirement['value']))}")
        print(f"{len(payload['changes'])} change(s): " +
              ", ".join(f"{safe(k)}={safe(v)}" for k, v in (payload.get('counts') or {}).items()))
        for change in payload["changes"]:
            decided = f" [{safe(change['decided'])}]" if change.get("decided") else ""
            print(f"  [{safe(change['materiality'])}] {safe(change['key'])}{decided}\n"
                  f"      {safe(change['summary'])}")
            if change.get("evidence"):
                print(f"      evidence: {safe(change['evidence'].get('source_id'))} "
                      f"{safe(change['evidence'].get('url'))}")
        print("\n" + safe(payload["note"]))
        return 0

    if args.command == "validate":
        revision = revisions.load_revision(cdir, args.revision_id)
        if revision.get("status") == "reconciled":
            problems = revisions.validate(revision, active, catalogue_dir=cdir)
        else:
            # The same prerequisites activation enforces, including the approval
            # record, approved ancestry and hash-bound dependencies.
            problems = revisions.activation_problems(revision, active, cdir)
        if not problems and revision.get("status") == "reconciled":
            try:
                publication = revisions.publishable_revision(cdir)
                if publication.get("revision_id") != args.revision_id:
                    raise ValueError("active catalogue does not match this reconciliation record")
            except (OSError, ValueError, KeyError) as exc:
                problems.append(f"reconciliation publication check failed: {exc}")
        if not problems:
            message = ("PASS — reconciliation publication checks passed"
                       if revision.get("status") == "reconciled"
                       else "PASS — revision can be activated")
            print(message)
        else:
            print("FAIL")
        for problem in problems:
            print(" -", safe(problem))
        return 0 if not problems else 1

    if args.command == "approve":
        decisions = {key: "accept" for key in args.accept}
        decisions.update({key: "reject" for key in args.reject})
        try:
            revision = revisions.approve(cdir, args.revision_id, decisions, by=args.by, note=args.note,
                                         catalogue=active)
        except ValueError as exc:
            print(f"cannot record decisions: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(revisions.review(revision), indent=2, default=str))
            return 0
        print(f"{revision['revision_id']} is {revision['status']}")
        for entry in revision.get("approvals") or []:
            print(f"  {entry['by']} at {entry['at']}"
                  + ("" if entry["complete"] else f" — still outstanding: {', '.join(entry['outstanding'])}"))
        if revision.get("validation") and not revision["validation"]["ok"]:
            print("\nvalidation problems:")
            for problem in revision["validation"]["problems"]:
                print(" -", safe(problem))
            return 1
        print("\nvalidated: activate when ready." if revision.get("status") != "reconciled"
              else "\nvalidated: explicit owner approval is recorded for publication review.")
        return 0

    if args.command == "activate":
        try:
            result = revisions.activate(cdir, args.revision_id, by=args.by, dry_run=args.dry_run)
        except (ValueError, KeyError, LockUnavailable) as exc:
            print(f"cannot activate: {exc}", file=sys.stderr)
            return 2
        verb = "would activate" if args.dry_run else "activated"
        print(f"{verb} {result['revision_id']}: {result['from_version']} → {result['to_version']} "
              f"({result['changes']} change(s))")
        if result.get("archive"):
            print(f"previous catalogue archived at {result['archive']}")
        return 0

    if args.command == "rollback":
        try:
            result = revisions.rollback(cdir, args.version, by=args.by, dry_run=args.dry_run,
                                        reason=args.reason)
        except (ValueError, KeyError, LockUnavailable) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        verb = "would roll back" if args.dry_run else "rolled back"
        print(f"{verb}: {result['from_version']} → {result['to_version']} (revision {result['revision_id']})")
        return 0

    if args.command == "reconcile":
        try:
            changes = json.loads(args.changes.read_text(encoding="utf-8"))
            if not isinstance(changes, list):
                raise ValueError("changes file must contain a JSON list")
            result = revisions.reconcile(
                cdir, args.revision_id, base_version=args.base_version,
                source_ref=args.source_ref, source_commit=args.source_commit,
                merged_by=args.merged_by, merged_at=args.merged_at,
                expected_catalogue_sha256=args.expected_catalogue_sha256,
                changes=changes, note=args.note)
        except (OSError, ValueError, KeyError, LockUnavailable) as exc:
            print(f"cannot reconcile catalogue provenance: {exc}", file=sys.stderr)
            return 2
        print(f"recorded provenance for {result['revision_id']} at {result['version']} "
              f"(SHA-256 {result['catalogue_sha256']}); owner approval still required")
        print(f"archived current catalogue at {result['archive']}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

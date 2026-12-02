# Catalogue approval contract

One record decides three questions: may this catalogue be published, may a later
revision be activated on top of it, and is the served file the approved one. This
page is the contract between the product machinery (`wolfmark_ledger/catalogue_revisions.py`)
and the private publisher. Both sides implement the same checks; neither invents
approval from a merge, a version number or a newer file.

## The record

A revision record is approval evidence only when **all** of these hold:

| Field | Requirement |
| --- | --- |
| `status` | `activated` or `reconciled` |
| `applied_version` / `proposed_version` | both equal the catalogue version |
| `active_catalogue_sha256` | full lowercase SHA-256 of the catalogue **bytes** |
| `validation.ok` | `true` |
| `approvals[]` | at least one entry with `complete: true` and a non-empty `by` |
| `decisions` | every key in `diff.blocking` is `accept` or `reject` |
| `history` | `activated` for status `activated`; `reconciled` for status `reconciled` |
| reconciled extras | provenance kind `github_merge_provenance`, a SpendSense pull URL, a full 40-hex commit, the same digest, and every changed key decided `accept` |

The product computes this once in `_approved_record()`; publication
(`publishable_revision()`) and ancestry (`ancestry_evidence()`) both call it, so
the two answers cannot drift.

## States

- **approved** — exactly one record matches the active version *and* its digest.
- **unapproved** — no record matches. A record that agrees on version but not on
  bytes is not evidence; a merged PR is not approval; a newer catalogue is not
  approval.
- **ambiguous** — two or more records match. Never resolved by picking one.

Activation of a revision is allowed only from `approved`. A complete approval of
the *later* revision does not approve its base: the base must carry its own
explicit, hash-bound approval first (for example, approving the reconciled
`2026-11-06.1` record on its own evidence).

## Dependencies

A revision may declare `requires: [revision_id, …]`. Activation refuses until
each required revision is `activated`, and refuses if one landed at a different
version — a dependent revision must be re-staged against the version its
predecessor produced. A missing or misspelled requirement is an error at staging
time, never a silently unenforced note.

## Publication eligibility

Only `material` changes are eligible for subscription news (`publishable_changes()`).
A verification-only re-read is `verification_refreshed` with `cosmetic`
materiality and is excluded by construction, so it cannot become a subscription
event.

## What each side owns

- **Product**: the record definition above, activation gates, dependency gates and
  the materiality classification.
- **Publisher (private)**: the same validation before publishing, a durable
  root-owned receipt of the publication event (approved version, catalogue digest,
  served feed digest, revision id, approver, timestamp), and the refusal to
  publish bytes that no approval binds.

Neither side edits the other's files. The shared surface is the record and these
rules, not an import of user-writable code into the publisher.

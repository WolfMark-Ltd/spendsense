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
| `approvals[]` | at least one entry with `complete: true`, a non-empty `by`, and — for a reconciled record — `kind: "owner_review"` |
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

Activation is allowed only from the **approved** status, and only with a complete
named approval on that revision. `staged` is never sufficient, even when nothing
blocks: a revision with no material changes still needs `approve` to record who
accepted it, or the next activation would have no ancestry record to rely on. A
complete approval of the *later* revision does not approve its base: the base must
carry its own explicit, hash-bound approval first (for example, approving the
reconciled `2026-11-06.1` record on its own evidence).

`activation_problems()` is the single prerequisite list: content validation, the
active/base-version match, approved status, a complete named approval, approved
hash-bound ancestry, and every dependency rule below. The CLI `validate` and
`activate()` both call it, so `validate` cannot report PASS while activation would
refuse — including for a stale revision that is still approved but was staged
against an older catalogue.

## Dependencies

A revision may declare `requires: [revision_id, …]`. Activation refuses until
each required revision is `activated`, carries a complete named approval, landed
at exactly the dependent revision's base version, **and** its recorded
`active_catalogue_sha256` equals the active catalogue bytes. Version and status
alone are not enough: a rollback followed by a different revision taking the same
version leaves the record's version equal but its bytes different, and the
dependency must fail. A dependent revision is therefore re-staged against the
version its predecessor produced. Blank, missing, self-referential or misspelled
requirements are errors at staging time, never silently unenforced notes.

A dependency can also state `preconditions` about what must be true after the
predecessor lands:

- `{"kind": "decision", "revision_id": …, "key": …}` — that decision on the
  required revision must be `accept`. Activating the predecessor proves it ran,
  not that it accepted the change the dependent revision needs.
- `{"kind": "plan_field", "plan_id": …, "field": …, "value": …}` — the active
  catalogue must hold that value after activation, compared with the type the
  catalogue stores (a numeric requirement is numeric, not text). The plan and the
  field must exist: a missing plan or field fails, including when the requirement
  is `null`. The CommandCode wallet uses both kinds: the retirement decision must
  be accepted *and* `commandcode.provider`'s verification status must be
  `retired`. A predecessor that activated while rejecting the retirement passes
  neither, and a later price-only revision cannot revive the retired plan.

## Publication eligibility

Only material changes with an explicit `accept` decision are eligible for
subscription news (`publishable_changes()`). A rejected change was not applied, so
announcing it would be false. A verification-only re-read is
`verification_refreshed` with `cosmetic` materiality, advances only
`checked_at`, and is excluded by construction; it cannot change a plan's
lifecycle status or become a subscription event.

## Source register

`catalogue/sources.json` is generated from `plans.json` plus the reviewed
`catalogue/source-overrides.json`. The overrides carry corrected URLs, retrieval
metadata and notes, so regeneration is reproducible without editing the active
(unapproved) catalogue, and alias rows never carry `cited_by`. After an
activation that adds a plan, run `python3 scripts/register-sources.py --write`
and commit `catalogue/sources.json` with the catalogue; the register coverage
tests fail until that step is done.

## What each side owns

- **Product**: the record definition above, activation gates, dependency gates and
  the materiality classification.
- **Publisher (private)**: the same validation before publishing, a durable
  root-owned receipt of the publication event (approved version, catalogue digest,
  served feed digest, revision id, approver, timestamp), and the refusal to
  publish bytes that no approval binds.

Neither side edits the other's files. The shared surface is the record and these
rules, not an import of user-writable code into the publisher.

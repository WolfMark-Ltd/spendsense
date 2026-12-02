# SpendSense release verification procedure

A repeatable, evidence-based installation, upgrade and recovery check for a
release candidate. It is designed to run against **isolated** Hermes state —
never the operator's live profile or Desktop storage — and to be reused for
every future release, not just the build it was first exercised on.

Worked example values in this document use the 0.6.54 candidate
(`5ddfd574562c9b052c166d1eb3940e3409629303`, upgrading from `v0.6.51` /
`1540dae21b2f85c885a0b3dfa13933f281981ca6`). Substitute the candidate's own
values; the steps do not change.

## Scope and authority

- Covers: fresh install, upgrade, same-version reinstall, version mismatch,
  stale Desktop files, failed/interrupted install, rollback and re-upgrade,
  data preservation, captured-data deletion scope, file permissions and
  platform-coverage honesty.
- Does not cover: financial-correctness acceptance, UX acceptance, catalogue
  submission, telemetry implementation, or any production deployment. Release
  gates stay owned by the private launch tracker; this procedure supplies
  evidence, never gate verdicts.
- Preserves Rule 62 and all existing financial semantics: verification must
  not change accounting, display or pricing behaviour. No version bump,
  merge, deployment or live-data operation happens inside this procedure.

## Prerequisites

- A Mac or Linux host with Hermes Agent installed (`hermes --version`),
  plus `git`, `curl`, `shasum`/`sha256sum`, `python3` and Node.js.
- The candidate's full 40-character commit SHA (`$REF`) and the previous
  supported release SHA (`$PREV`, usually the latest tag).
- Repository CI green on `$REF` (all five jobs), checked independently —
  CI is a precondition, not a substitute for this procedure.

## Isolation contract

Every step runs under two environment overrides that Hermes honours:

| Variable | Isolates | Consumed by |
| --- | --- | --- |
| `HERMES_HOME=$QA/<case>/hermes-home` | Backend: plugins, plugin-data, profiles, auth, installs | `hermes` CLI and `hermes serve` |
| `HERMES_DESKTOP_USER_DATA_DIR=$QA/<case>/desktop-user-data` | Desktop app storage: leveldb ledger, connections, caches | Hermes Desktop (Electron) at launch |

A separate Hermes *profile* alone is insufficient: profiles share one home's
`desktop-plugins/` and keychain scope. Use one `$QA/<case>` directory per
scenario. A first run under a fresh `HERMES_HOME` self-provisions an
isolated runtime (`installs/`, bundled plugins); the shared Hermes checkout
is never modified by these steps.

One operator constraint: Hermes runs **one `serve` backend per OS user**
(host-singleton rendezvous). Isolated backends are exercised
**sequentially**: stop one (`Ctrl-C`/TERM of its own process — never
`hermes serve --stop`, which targets every server on the host) before
starting the next.

Authenticated API access in isolation uses a disposable dashboard token:

```bash
export HERMES_DASHBOARD_SESSION_TOKEN=ssqa-<case>-token-001
hermes serve --host 127.0.0.1 --port 0 --skip-build </dev/null
# wait for: HERMES_BACKEND_READY port=<PORT>
curl -H "Authorization: Bearer $HERMES_DASHBOARD_SESSION_TOKEN" \
  http://127.0.0.1:<PORT>/api/plugins/spend-sense/health
```

`--port 0` auto-assigns a loopback port; `--skip-build` skips the web-UI
build, which install verification does not need.

## Stage 0 — Groundwork

1. Create a clean worktree at the candidate: it is the approved source of
   truth for every later byte comparison.
   ```bash
   git worktree add --detach /tmp/ss-qa/worktree-<ver> $REF
   ```
2. Record the approved identity quartet from that tree:
   - `plugin.yaml` version, `dashboard/plugin_api.py` `VERSION` and
     `API_CONTRACT`, `desktop/plugin.js` `PLUGIN_VERSION` and
     `REQUIRED_BACKEND_CONTRACT`.
   - `shasum -a 256 desktop/plugin.js` — the approved Desktop digest.
3. Run the pairing-contract fixture suite (labels apply: these stub the
   Hermes SDK, they do not launch the native app):
   ```bash
   cd /tmp/ss-qa/worktree-<ver>
   npm ci --prefix test/harness
   python3 scripts/managed-tests.py browserless compatibility.test.mjs
   ```
   All tests must pass before install work starts.

## Stage 1 — Fresh install

1. `hermes plugins install WolfMark-Ltd/spendsense --ref $REF --yes-deps --enable`
   under a fresh `$QA/iso-fresh` home (stdin from `/dev/null`).
2. Verify the backend half:
   - `git -C $HOME/plugins/spend-sense rev-parse HEAD` equals `$REF`;
     `git status --short` is empty; `plugin.yaml` declares the candidate.
   - `.install-metadata.json` names `spend-sense` pinned at `$REF` with the
     expected source URL.
3. Reconcile the Desktop half with Hermes' own reconciler (the same
   function the backend's `POST /api/desktop-plugins/reconcile` route
   invokes; headless form):
   ```bash
   hermes-venv-python /path/to/native_reconcile.py $HOME
   ```
   Expect `touched: [<home>/desktop-plugins/spend-sense]`, `refused: []`.
4. Start the isolated backend and read the live pairing triple from
   `/health`: `version`, `build.revision == $REF`,
   `build.desktop_sha256 == shasum(desktop-plugins/spend-sense/plugin.js)
   == approved source digest`, `build.contract == API_CONTRACT`.
5. Save: health JSON, install metadata, package marker, published digest.

Pass criteria: exact revision installed, metadata pinned, published bytes
identical to approved source, live triple agrees on all three values.

## Stage 2 — Synthetic data and pre-upgrade snapshot

Seed user data through the real API (plus the real collector for usage —
hook payloads synthetic, recording code genuine). Nothing here touches live
data; the isolated home starts with no credentials.

1. Plant label-only credential slots (no secrets) in the isolated
   `auth.json`, e.g.
   `{"credential_pool": {"anthropic": [{"label": "qa-slot"}]}}` (`chmod 600`).
2. `POST /membership/discover` (default `native=false` makes no provider
   calls), then `GET /membership/accounts`.
3. Confirm one plan: `GET /membership/plans`, pick the family's plan id,
   `PUT` the full account document back with `?if_rev=` (a body-carried
   `rev` also works as a fallback). Add one fee override with a valid
   reason (`other` with a note is the neutral choice), one seat revision,
   one exhaustion mark.
4. Save one billing profile (needs `billing_cycle.day` 1–31), one budget
   (needs the `GET /budgets` revision), one dated FX rate
   (`{currency, usd_per_unit, as_of, source}`), one news-settings write.
5. Record several usage rows via the installed collector with distinct
   synthetic `api_request_ids` and catalogue-priced models; confirm via
   `GET /analytics?days=30` (calls, tokens, `list_usd`, full pricing).
6. Snapshot: `shasum` of every `plugin-data/spend-sense/*.json`, a logical
   dump of `usage.db` rows (event, provider, model, tokens, outcome —
   compare content, never raw database bytes, which legitimately change
   with WAL/checkpoint activity), and the `GET` payloads for accounts,
   budgets, billing, FX and analytics.
7. Take a cold backup copy of `plugin-data/spend-sense/` with the server
   stopped. This is the restore point for every later stage.

## Stage 3 — Upgrade from the previous release

Use a second isolated home installed at `$PREV` (Stage 1 with `$REF :=
$PREV`), seeded per Stage 2, then moved to `$REF`:

1. `hermes plugins check-updates` (read-only). Note: a pinned plugin
   reports `up to date` with no Latest version — pin moves are always
   manual.
2. `hermes plugins update spend-sense` must refuse a pinned plugin and
   print the force-ref command. That refusal protects the pin; it proves
   nothing about installed bytes.
3. Apply the documented move:
   ```bash
   hermes plugins install https://github.com/WolfMark-Ltd/spendsense.git \
     --force --ref $REF --yes-deps --enable
   ```
4. Before restarting anything, re-hash every JSON store: the installer
   must leave them byte-identical.
5. Reconcile the Desktop half (Stage 1 step 3) and confirm the published
   digest now equals the candidate's approved digest.
6. Restart the isolated backend and re-read `/health` plus every Stage 2
   payload. Expect: new version/revision/contract/digest, identical
   memberships (plan, override, seats, exhaustion), billing, budgets, FX,
   and identical analytics totals (calls, tokens, `list_usd`, priced share).
   One legitimate difference: derived `fee.at` timestamps re-evaluate at
   read time and are not stored data.

## Stage 4 — Same-version reinstall

Re-run the Stage 3 move with the already-installed `$REF`:

1. All JSON stores stay byte-identical.
2. Reconcile re-copies identical bytes (same digest, newer file mtime):
   the current Hermes reconciler compares source timestamps, so a
   same-bytes reinstall always recopies. Harmless, but note it — a
   content-based reconciler would skip it.

## Stage 5 — Version mismatch

Mismatch detection has three independent layers; verify each at its own
level and label the evidence honestly:

1. **Backend identity (native).** Serve a contract-divergent backend in an
   isolated home and read its `/health` triple. If the installer cannot
   fetch the old pin (see Stage 7), self-clone at the old SHA and adopt it:
   ```bash
   git clone <url> $HOME/plugins/spend-sense
   git -C $HOME/plugins/spend-sense checkout -q $OLD_SHA
   hermes plugins adopt spend-sense && hermes plugins enable spend-sense
   ```
2. **File skew (native).** Stage a mixed pair (new `plugin.js` bytes beside
   an old backend, or vice versa) and show the published digest differs
   from both the source digest and the backend-advertised
   `build.desktop_sha256`. No app launch is needed to prove detectability.
3. **In-app warning (fixture).** The UI's pair check is covered by
   `test/compatibility.test.mjs` (Stage 0 step 3): new-UI/old-backend
   warns (required contract unmet), old-UI/new-backend degrades safely by
   design. Cite the run; do not present it as a native app test.

A genuine native app pass — launching Hermes Desktop against the isolated
backend and observing the warning — remains an explicit owner step (see
Stage 11); it cannot be driven headlessly.

## Stage 6 — Stale installed Desktop files

Hermes reconciles installed (non-linked) Desktop halves by source
timestamp: a published copy whose marker `sourceMtimeMs` is not older than
the package's is kept without comparing bytes. Prove the mechanism and the
detection in isolation:

1. Record the published digest and marker `sourceMtimeMs`.
2. Change the source `plugins/spend-sense/desktop/plugin.js` bytes and pin
   its mtime backwards (`touch -t`), simulating a timestamp-preserving
   restore or checkout.
3. Reconcile: expect `touched: []` — the stale copy is kept. Detection is
   the hash comparison: published digest differs from both the source file
   and the backend-advertised `build.desktop_sha256`.
4. Heal: `git checkout -- desktop/plugin.js` in the installed tree,
   `touch` it current, reconcile again — the copy republishes and all
   three digests agree.

Upstream `NousResearch/hermes-agent#154773` (open at last check) would make
both reconcilers compare bytes; until it ships, stale copies remain
possible and every release must re-verify this stage.

## Stage 7 — Failed and interrupted installation

1. **Invalid pin.** Install with a bogus `--ref`: expect a clean git error,
   nothing installed, `plugins/` unchanged.
2. **Kill mid-install.** Start a fresh install, terminate the process
   mid-clone, then inspect: the live plugin name must be untouched; only
   a staging directory (`plugins/.install-*`, owner-only) may remain.
   Re-running the same install must succeed with a clean tree at the exact
   SHA. Note any orphaned `.install-*` staging as hygiene debt — the
   installer does not currently reap it.
3. **Old-pin fetch race (known upstream defect).** Installing or moving to
   an older pin can fail with `Installed file
   .git/objects/bitmap-ref-tips_* is not readable` (or `maintenance.lock`),
   misclassified as a permissions error with retry advice that does not
   help. The failure is atomic — the previous install is left intact —
   but no retry of the same command succeeds. Workaround for QA: the
   self-clone plus `adopt` path from Stage 5. Record every occurrence;
   a fix belongs upstream in the installer's readability scan, which must
   tolerate files git creates and deletes beneath it.

## Stage 8 — Rollback and re-upgrade

Roll back per [RELEASING.md](../RELEASING.md): the backend tree, the
Desktop half, and only the `spend-sense` entry of `.install-metadata.json`.
`plugin-data` is replaced only when the older build cannot read it.

1. Stop the isolated backend. In the installed clone:
   ```bash
   git fetch -q origin $PREV_SHA   # installer clones are shallow; the old
                                   # commit is usually absent until fetched
   git checkout -q $PREV_SHA
   ```
   then set `spend-sense.revision` to `$PREV_SHA` in
   `plugins/.install-metadata.json` (that entry only).
2. Reconcile the Desktop half and confirm the previous digest republishes.
3. Restart the backend: `/health` must report the old version, revision,
   contract and digest, and every Stage 2 payload must read back
   identically — the older build reads the newer build's data.
4. Re-upgrade with the native Stage 3 move, reconcile, restart, and
   re-verify the full preservation comparison.

## Stage 9 — Captured-data deletion scope

On a seeded isolated home (server running), snapshot the whole home tree
(hashes per file, excluding volatile runtime state: installs, logs,
caches, sessions, locks, WAL sidecars):

1. **Erase usage.** `POST /settings/erase-usage-ledger` with a wrong or
   missing `confirm` must return 400 and change nothing. With
   `{"confirm": "ERASE_CAPTURED_USAGE"}` it returns the deleted call count
   and removes exactly `usage.db`, `usage.db-wal` and `usage.db-shm`,
   rotating the `usage.db.generation` marker. The tree diff must show no
   other change — memberships, plans, fees, billing rules, budgets, FX,
   news, `auth.json` and all Hermes state byte-identical. `/health` then
   reports the event store missing; the next recorded call recreates it.
2. **Reset user data.** `POST /settings/reset-user-data` with
   `{"confirm": "RESET_USER_ENTERED_DATA"}` empties memberships, seat
   history, entitlements, billing profiles and budgets (absent files are
   created as empty documents — semantically empty, not byte-absent) and
   retains the captured usage ledger byte-identical, plus all Hermes
   profile data, credentials and catalogues. Wrong confirmation: 400,
   nothing changes.
3. Explicitly confirm the Desktop-recorded ledger is untouched by both:
   it lives in Desktop app storage, outside `plugin-data`, and neither
   endpoint reaches it.

## Stage 10 — File permissions and platform notes

1. POSIX homes: the Hermes home and `plugin-data/spend-sense/` must be
   `0700`; JSON stores, `usage.db*` and the generation marker `0600`
   (empty `.lock` files at `0644` carry no data). SpendSense heals
   world-readable stores on writer connect — verify a `0644` store from an
   older build becomes `0600` after upgrade.
2. Windows ACLs are explicitly out of scope for the store hardener
   (POSIX-only call); record that boundary rather than re-testing it.
3. Desktop app storage (`Local Storage/leveldb`) is owner-only by
   Electron default; verify by listing, never by copying live data.
4. Platform honesty matrix — record per release, per OS, what level each
   area actually reached:

   | Area | Mac | Linux | Windows |
   | --- | --- | --- | --- |
   | Python/Node suites | CI + local | CI native | CI native |
   | Chromium layout | CI native | CI native | not covered (explicit) |
   | Backend install/upgrade/recovery | isolated native (this procedure) | CI suites only | CI suites only |
   | Desktop install flow | isolated files + owner app launch | not covered | not covered |
   | File locking | POSIX flock tested | CI native | Job Object + CI native |

   Never claim platform acceptance without the corresponding native
   evidence. Fixture, suite and file-level results are labelled as such.

## Stage 11 — Native Desktop app pass (owner step)

The headless stages above cannot launch the Electron app. For each
release, the owner (or a Mac with a display) runs once:

1. Quit Hermes Desktop fully, then launch it with the isolated pair:
   ```bash
   HERMES_HOME=$QA/<case>/hermes-home \
   HERMES_DESKTOP_USER_DATA_DIR=$QA/<case>/desktop-user-data \
   hermes desktop
   ```
   (or the equivalent `open` of the `Hermes.app` built from the verified
   Hermes revision). Fresh isolated user-data has no connections: connect
   only to the isolated backend from Stage 1.
2. Confirm the SpendSense sidebar entry, the pairing state in Settings
   diagnostics (revision, contract, digest vs the Stage 1 record), and one
   read pass over Overview, Usage, Costs, Memberships, Reports, Model
   News and Settings without backend-read errors.
3. Confirm the live `~/Library/Application Support/Hermes` tree is
   untouched (its LevelDB mtimes predate the session).
4. For mismatch: repeat against the Stage 5 backend and observe the
   in-app recovery notice; do not edit data while mismatched.

## Stage 12 — Upstream installer review

Each release, re-check the two WolfMark upstream contributions and record
their state — both change what public installation can rely on:

- `NousResearch/hermes-agent#154773` — byte-based installed-half
  reconciliation (cures Stage 6 staleness). While open, stale Desktop
  copies remain possible on every Hermes build.
- `NousResearch/hermes-agent#157234` — unified Git preview shows the
  manifest package name for both halves. While open, the install preview
  labels the Desktop half with the repository name (`spendsense`) while
  the installed folder correctly uses the package name (`spend-sense`):
  cosmetic only, no functional impact.

Verify against the installed Hermes source (`desktop_plugin_halves.py`
freshness gate, `plugins_cmd_inspect.py` preview naming), not just the PR
page: an open PR is not shipped, and a merged PR is not in every build.

## Stage 13 — Telemetry limitations (read-only)

Unresolved hook-telemetry limits (MoA advisor attribution, retry/fallback
attempt identity, billed-vs-recorded auxiliary gaps) are tracked in the
private launch findings and owned by paused backend work. Release QA
assesses their *release implications* read-only: confirm the current code
state and finding status, record the worst-case accounting direction
(over- vs under-count) and the affected population, and propose launch
wording or deferral. It never resumes telemetry implementation, rewrites
collectors, or revalues history.

## Evidence handling

- One directory per run, e.g. `/tmp/ss-qa/evidence/<ver>/`, with
  `health-*.json`, install metadata, package markers, published digests,
  API payload snapshots, usage-row dumps and check logs.
- Compare JSON stores by hash and usage databases by logical row content.
- Keep the cold pre-upgrade backup until the candidate is accepted.
- Evidence never includes live user data, credentials, tokens, private
  paths or unredacted logs; tokens in this procedure are disposable
  per-run values.

## Known issues log

Recorded during the 0.6.54 pass; re-test each release:

1. Installer readability scan races git temp files on older pins
   (`bitmap-ref-tips_*`, `maintenance.lock`), failing installs that only
   need deeper history. Atomic (nothing half-installed) but the
   permissions-fix advice is wrong. Upstream fix proposed, not filed.
2. Interrupted installs orphan `plugins/.install-*` staging (~12 MB per
   incident, owner-only). Retry heals; nothing reaps the staging.
3. Pinned plugins report `up to date` under `check-updates` with no
   Latest version; `update` refuses with the manual move command. Correct
   behaviour, but operators must know pin moves are manual.
4. Installer clones are shallow: manual rollback needs `git fetch origin`
   before checking out the older pin.
5. One `serve` backend per OS user: isolated verification is sequential
   per host; parallel cases need separate users or hosts.
6. `reset-user-data` creates empty store documents for files that were
   absent (semantically empty, not byte-absent) — fine for resets, but
   the backup/restore invariant (absent stays absent) applies to restore,
   not reset.
7. Windows file ACLs are out of scope for the store hardener; POSIX
   permissions are enforced and self-healing.

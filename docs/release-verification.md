# SpendSense release verification procedure

A repeatable, evidence-based installation, upgrade and recovery check for a
release candidate. It is designed to run against **isolated** Hermes state —
never the operator's live profile or Desktop storage — and to be reused for
every future release, not just the build it was first exercised on.

Worked example values in this document use the historical 0.6.54 candidate
(`5ddfd574562c9b052c166d1eb3940e3409629303`, upgrading from `v0.6.51` /
`1540dae21b2f85c885a0b3dfa13933f281981ca6`). Substitute the candidate's own
values; the steps do not change. The worked example predates the Projects tab
and contract 5 — read its version, contract and digest values as example
inputs only, never as current-source claims.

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
  plus `git`, `curl`, `shasum`/`sha256sum`, `python3` and Node.js 22.22.2+
  on the 22.x line, 24.15.0+ on the 24.x line, or 26.0.0+. The locked
  jsdom test harness enforces this range with `engine-strict`.
- The candidate's full 40-character commit SHA (`$REF`) and the previous
  supported release SHA (`$PREV`, usually the latest tag).
- Repository CI green on `$REF` (all five jobs), checked independently —
  CI is a precondition, not a substitute for this procedure.
- Set once per run, before any stage (values below are the worked
  example; substitute the release under test):
  ```bash
  QA=/tmp/ss-qa REF=5ddfd574562c9b052c166d1eb3940e3409629303 \
    PREV=1540dae21b2f85c885a0b3dfa13933f281981ca6
  ```
  Every later command uses these variables plus the per-case exports from
  the isolation contract. `$HOME` (the OS user's home) must never appear
  in an install path: the isolated home is always `$HERMES_HOME`.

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

Both overrides were verified honoured by Hermes Agent v0.23.5:
`HERMES_HOME` routes the CLI, the served backend and its
`desktop-plugins/` root (all install/serve evidence below was captured
that way), and `HERMES_DESKTOP_USER_DATA_DIR` routes Electron's userData
(proven with the real Electron runtime plus Hermes' own path resolver,
headless with no windows; the full GUI launch remains the Stage 11 owner
pass). Re-confirm both against the installed Hermes source when the
Hermes version changes.

Authenticated API access in isolation uses a disposable dashboard token.
Start every backend with the full per-case environment:

```bash
export HERMES_HOME=$QA/<case>/hermes-home
export HERMES_DESKTOP_USER_DATA_DIR=$QA/<case>/desktop-user-data
export HERMES_DASHBOARD_SESSION_TOKEN=ssqa-<case>-token-001
hermes serve --host 127.0.0.1 --port 0 --skip-build </dev/null
# wait for: HERMES_BACKEND_READY port=<PORT>, then export PORT=<PORT>
curl --fail -s -H "Authorization: Bearer $HERMES_DASHBOARD_SESSION_TOKEN" \
  http://127.0.0.1:$PORT/api/plugins/${ID:-spendsense}/health
```
(`$ID` is the plugin identity the tree under verification declares —
`spendsense` for current candidates, `spend-sense` for a pre-unification
`$PREV`; Stage 1 step 2 derives it. Everywhere below that names
`plugin-data/spendsense/`, `plugins/spendsense` or
`desktop-plugins/spendsense`, read `$ID` for the identity under
verification.)

`--port 0` auto-assigns a loopback port; `--skip-build` skips the web-UI
build, which install verification does not need.

Check discipline: every check command in this procedure exits non-zero on
failure (`curl --fail`, `test`, `shasum -c`, `python3` with explicit
`sys.exit(1)`). Stop at the first failure and record it; never proceed
past a red check to "see the rest".

## Stage 0 — Groundwork

1. Create a clean worktree at the candidate: it is the approved source of
   truth for every later byte comparison.
   ```bash
   git worktree add --detach $QA/worktree-<ver> $REF
   ```
2. Record the approved identity quartet from that tree:
   - `plugin.yaml` version, `dashboard/plugin_api.py` `VERSION` and
     `API_CONTRACT`, `desktop/plugin.js` `PLUGIN_VERSION` and
     `REQUIRED_BACKEND_CONTRACT`.
   - `shasum -a 256 desktop/plugin.js` — the approved Desktop digest;
     export it as `APPROVED_DESKTOP_SHA` for the digest checks below.
   - The previous release's digest, without a second checkout:
     ```bash
     PREV_DESKTOP_SHA=$(git show $PREV:desktop/plugin.js | shasum -a 256 | cut -d' ' -f1)
     ```
     Stages that verify the `$PREV` build compare against this, not the
     candidate digest (same for any `$MISMATCH_SHA` build: substitute its
     SHA in the same command).
3. Run the pairing-contract fixture suite (labels apply: these stub the
   Hermes SDK, they do not launch the native app):
   ```bash
   cd $QA/worktree-<ver>
   npm ci --prefix test/harness
   python3 scripts/managed-tests.py browserless compatibility.test.mjs
   ```
   All tests must pass before install work starts.

## Stage 1 — Fresh install

Export the per-case environment first (see the isolation contract), with
`<case>` = `iso-fresh`. Every path below hangs off `$HERMES_HOME`.

1. Install the candidate (stdin from `/dev/null`):
   ```bash
   hermes plugins install WolfMark-Ltd/spendsense --ref $REF --yes-deps --enable </dev/null
   ```
2. Verify the backend half. The install folder and metadata entry follow
   the `name:` the tree under verification declares — `spendsense` for
   current candidates, the legacy `spend-sense` when Stage 3 verifies a
   pre-unification `$PREV`:
   ```bash
   ID=spendsense; [ -d "$HERMES_HOME/plugins/$ID" ] || ID=spend-sense
   test "$(git -C "$HERMES_HOME/plugins/$ID" rev-parse HEAD)" = "$REF"
   test -z "$(git -C "$HERMES_HOME/plugins/$ID" status --short)"
   grep -q "^name: $ID" "$HERMES_HOME/plugins/$ID/plugin.yaml"
   ```
   When verifying `$REF` itself (not a Stage 3 `$PREV`), additionally assert
   `ID` resolved to `spendsense`. Plus `.install-metadata.json` names `$ID`
   pinned at `$REF` with the expected source URL.
3. Set the expected digest for this fresh install, then reconcile the
   Desktop half by invoking Hermes' own reconciler directly — the same
   `reconcile_desktop_halves_report` function the backend's
   `POST /api/desktop-plugins/reconcile` route calls (that route is
   Webapp-gated and answers 404 on plain `serve`, so the procedure
   calls the function instead):
   ```bash
   EXPECTED_DESKTOP_SHA=$APPROVED_DESKTOP_SHA
   ```
   No helper file is needed; the snippet below discovers the isolated
   home's committed interpreter from its own `facts.json` and fails
   loudly if discovery is ambiguous. It takes the expected digest from
   the caller's `$EXPECTED_DESKTOP_SHA` — never assigning it — and
   fails closed unless that digest and the isolated environment are
   valid:
   ```bash
   test -n "${HERMES_HOME:-}" -a -d "$HERMES_HOME/plugins"
   echo "$EXPECTED_DESKTOP_SHA" | grep -qE '^[0-9a-f]{64}$'
   HERMES_SRC=$(hermes --version | sed -n 's/^Install directory: //p')
   test -n "$HERMES_SRC" -a -f "$HERMES_SRC/hermes_cli/desktop_plugin_halves.py"
   VENV_PY=$(python3 -c "
   import glob, json, os, sys
   facts = glob.glob(os.path.join(os.environ['HERMES_HOME'], 'installs', '*', 'facts.json'))
   if len(facts) != 1:
       print('expected one install state, found: %s' % facts); sys.exit(1)
   venv = json.load(open(facts[0]))['packages']['venv']['environment']
   py = os.path.join(venv, 'bin', 'python')
   if not os.path.isfile(py):
       print('no venv python at %s' % py); sys.exit(1)
   print(py)")
   "$VENV_PY" - "$HERMES_SRC" "$HERMES_HOME" "$ID" <<'EOF'
   import hashlib, json, sys
   from pathlib import Path
   sys.path.insert(0, sys.argv[1])
   from hermes_cli.desktop_plugin_halves import reconcile_desktop_halves_report
   home = Path(sys.argv[2]).resolve()
   report = reconcile_desktop_halves_report(home, home / "desktop-plugins")
   if report.get("refused"):
       print("REFUSED:", json.dumps(report["refused"])); sys.exit(1)
   print("touched:", json.dumps(report.get("touched")))
   pub = home / "desktop-plugins" / sys.argv[3] / "plugin.js"
   print("published sha256:", hashlib.sha256(pub.read_bytes()).hexdigest() if pub.exists() else "ABSENT")
   EOF
   test "$(shasum -a 256 "$HERMES_HOME/desktop-plugins/$ID/plugin.js" | cut -d' ' -f1)" \
     = "$EXPECTED_DESKTOP_SHA"
   ```
   Expect `touched: ["<home>/desktop-plugins/$ID"]`, no `REFUSED`,
   and the published digest equal to the expected digest. Later stages
   reuse this same snippet; only the case (hence `$HERMES_HOME`) and the
   expected digest change.
4. Start the isolated backend (isolation-contract block) and read the live
   pairing triple from `/health`: `version`, `build.revision == $REF`,
   `build.desktop_sha256` equal to both the published file digest and the
   approved digest, `build.contract == API_CONTRACT`.
5. Save: health JSON, install metadata, package marker, published digest.

Pass criteria: exact revision installed, metadata pinned, published bytes
identical to approved source, live triple agrees on all three values.

## Stage 2 — Synthetic data and pre-upgrade snapshot

Seed user data through the real API (plus the real collector for usage —
hook payloads synthetic, recording code genuine). Nothing here touches live
data; the isolated home starts with no credentials.

1. Plant label-only credential slots (no secrets) in the isolated home's
   `$HERMES_HOME/auth.json`, e.g.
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
6. Snapshot: `shasum` of every `plugin-data/$ID/*.json`, a logical
   dump of `usage.db` rows (event, provider, model, tokens, outcome —
   compare content, never raw database bytes, which legitimately change
   with WAL/checkpoint activity), and the `GET` payloads for accounts,
   budgets, billing, FX and analytics.
7. Take a cold backup copy of `plugin-data/$ID/` with the server
   stopped. This is the restore point for every later stage.

## Stage 3 — Upgrade from the previous release

Use a second isolated home installed at `$PREV` (Stage 1 with `$REF` set to `$PREV` and `$EXPECTED_DESKTOP_SHA` set to `$PREV_DESKTOP_SHA`; Stage 1's `$ID` follows the identity `$PREV` declares — `spend-sense` before the unification), seeded per
Stage 2, then moved to `$REF`:

**Identity crossing.** When `$PREV` declares `spend-sense` and `$REF`
declares `spendsense`, steps 3–5 below do not apply directly: there is no
in-place update across the rename. Route the move through Stage 8A
instead (disable/remove the legacy plugin, copy `plugin-data/spend-sense/`
to `plugin-data/spendsense/` with the migration helper, then install
`$REF`), and only then continue with steps 4–5 against the new identity.
The steps as written are for same-identity upgrades and rollbacks.

1. `hermes plugins check-updates` (read-only). Note: a pinned plugin
   reports `up to date` with no Latest version — pin moves are always
   manual.
2. `hermes plugins update $ID` (the identity `$PREV` declares) must refuse
   a pinned plugin and print the force-ref command. That refusal protects
   the pin; it proves nothing about installed bytes.
3. Apply the documented move:
   ```bash
   hermes plugins install https://github.com/WolfMark-Ltd/spendsense.git \
     --force --ref $REF --yes-deps --enable
   ```
4. Before restarting anything, re-hash every JSON store: the installer
   must leave them byte-identical.
5. Set `EXPECTED_DESKTOP_SHA=$APPROVED_DESKTOP_SHA`, restart the
   isolated backend, reconcile via the Stage 1 snippet, and confirm the
   published digest now equals the candidate's approved digest.
6. Re-read `/health` plus every Stage 2 payload. Expect: new version/revision/contract/digest, identical
   memberships (plan, override, seats, exhaustion), billing, budgets, FX,
   and identical analytics totals (calls, tokens, `list_usd`, priced share).
   One legitimate difference: derived `fee.at` timestamps re-evaluate at
   read time and are not stored data.

## Stage 4 — Same-version reinstall

Re-run the Stage 3 move with the already-installed `$REF`:

```bash
EXPECTED_DESKTOP_SHA=$APPROVED_DESKTOP_SHA
```

1. All JSON stores stay byte-identical.
2. With the backend running, reconcile via the Stage 1 snippet: it
   re-copies identical bytes (same digest, newer file mtime) because the
   current Hermes reconciler compares source timestamps, so a same-bytes
   reinstall always recopies. Harmless, but note it — a content-based
   reconciler would skip it.

## Stage 5 — Version mismatch

Mismatch detection has three independent layers; verify each at its own
level and label the evidence honestly:

1. **Backend identity (native).** Serve a contract-divergent backend in an
   isolated home and read its `/health` triple. Let `$MISMATCH_SHA` be the
   older contract-divergent SHA under test. If the installer cannot
   fetch that pin (see Stage 7), self-clone at it and adopt it (with the
   case environment exported so `$HERMES_HOME` is the isolated home).
   Set `$EXPECTED_DESKTOP_SHA` to that build's digest (Stage 0 command
   with `$MISMATCH_SHA`) before reconciling:
   ```bash
   git clone https://github.com/WolfMark-Ltd/spendsense.git "$HERMES_HOME/plugins/spendsense"
   git -C "$HERMES_HOME/plugins/spendsense" checkout -q $MISMATCH_SHA
   hermes plugins adopt spendsense && hermes plugins enable spendsense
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

1. Set `EXPECTED_DESKTOP_SHA=$APPROVED_DESKTOP_SHA` (the stale copy
   under test is the candidate's own published bytes), record the
   published digest and marker `sourceMtimeMs`, then stop the isolated
   backend: the probe edits the installed tree, so no backend may be
   running while its bytes are unapproved.
2. Change the source `$HERMES_HOME/plugins/spendsense/desktop/plugin.js`
   bytes and pin its mtime backwards (`touch -t`), simulating a
   timestamp-preserving restore or checkout.
3. Reconcile via the Stage 1 snippet: expect `touched: []` — the stale
   copy is kept. Detection is the hash comparison: the published digest
   still matches the last backend-advertised `build.desktop_sha256` but
   differs from the changed source file — the copy is stale exactly
   because the reconciler never looked at the bytes.
4. Heal: `git checkout -- desktop/plugin.js` in the installed tree,
   `touch` it current, reconcile again via the snippet — the copy
   republishes and source, published and approved digests agree. Only
   then restart the backend and re-check `/health`, confirming the probe
   left the running build unharmed.

Upstream `NousResearch/hermes-agent#154773` (open at last check) would make
both reconcilers compare bytes; until it ships, stale copies remain
possible and every release must re-verify this stage.

## Stage 7 — Failed and interrupted installation

1. **Invalid pin.** Install with a bogus `--ref`: expect a clean git error,
   nothing installed, `plugins/` unchanged.
2. **Kill mid-install.** Start a fresh install, terminate the process
   mid-clone, then inspect: no `spendsense` directory may exist yet; only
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
Desktop half, and only the `spendsense` entry of `.install-metadata.json`.
`plugin-data` is replaced only when the older build cannot read it.

1. Stop the isolated backend. In the installed clone:
   ```bash
   git fetch -q origin $PREV   # installer clones are shallow; the old
                               # commit is usually absent until fetched
   git checkout -q $PREV
   ```
   then set `spendsense.revision` to `$PREV` in
   `$HERMES_HOME/plugins/.install-metadata.json` (that entry only).
2. Set `EXPECTED_DESKTOP_SHA=$PREV_DESKTOP_SHA`, restart the
   backend, reconcile via the Stage 1 snippet, and confirm the previous
   digest republishes.
3. `/health` must report the old version, revision, contract and digest,
   and every Stage 2 payload must read back identically — the older build
   reads the newer build's data.
4. Set `EXPECTED_DESKTOP_SHA=$APPROVED_DESKTOP_SHA` and re-upgrade
   with the native Stage 3 move, restart, reconcile via the Stage 1
   snippet, and re-verify the full preservation comparison.

## Stage 8A — Pre-unification identity migration rehearsal (disposable data)

Exercises the `spend-sense` → `spendsense` upgrade on a disposable home
seeded in the old layout. Synthetic data only — never rehearse against a
live profile. The seed stands in for a pre-unification install:

```bash
export LEGACY_HOME=$QA/iso-legacy/hermes-home
mkdir -p "$LEGACY_HOME/plugin-data/spend-sense"
# Seed through the candidate's real store code (run from the candidate
# checkout) so the fixture carries the supported schema and stays inside
# the 180-day retention window.
HERMES_HOME="$LEGACY_HOME" PYTHONPATH=. python3 - <<'EOF'
import json, os, time
from pathlib import Path
from wolfmark_ledger import billing, membership_store, store
store.PLUGIN_NAME = "spend-sense"  # seed under the legacy namespace
now = time.time()
for i in range(2):
    assert store.record({"event_id": f"ev-{i}", "ts": now - i,
                         "provider": "openai", "model": "gpt-fixture",
                         "outcome": "ok", "input_tokens": 100,
                         "output_tokens": 10})
writer = store.connect_writer(); writer.commit(); writer.close()
base = Path(os.environ["HERMES_HOME"]) / "plugin-data" / "spend-sense"
membership_store.save_account(
    {"id": "acct-fixture", "family": "openai", "route_slugs": ["openai"]},
    base / "memberships.json")
billing.save_profile({"id": "rule-fixture", "provider": "openai", "kind": "api"},
                     base / "billing-profiles.json")
(base / "fx-rates.json").write_text(json.dumps({"version": 1, "rates": [
    {"currency": "EUR", "usd_per_unit": 1.09, "as_of": "2026-12-01",
     "source": "fixture"}]}))
EOF
```

1. Dry-run must list the files and copy nothing (no `spendsense` directory
   appears); `--apply` must copy and verify (hashes, `quick_check`, row
   counts), leaving the legacy directory byte-identical:

   ```bash
   python3 scripts/migrate-identity.py --home "$LEGACY_HOME"
   python3 scripts/migrate-identity.py --home "$LEGACY_HOME" --apply
   diff -r "$LEGACY_HOME/plugin-data/spend-sense" "$LEGACY_HOME/plugin-data/spendsense"
   ls -ld "$LEGACY_HOME/plugin-data/spendsense"  # drwx------ on POSIX
   ```
   On POSIX the migrated directories are owner-only (0700) and copied
   files owner-only (0600); on Windows permissions are left to ACLs.
2. A second `--apply` must refuse (non-empty destination) and change
   nothing. Planting a sentinel file in the destination and re-running
   must also refuse without touching it.
3. Install `$REF` into this home (Stage 1 steps): the plugin folder is
   `plugins/spendsense`, the Desktop half publishes to
   `desktop-plugins/spendsense`, `/health` answers under
   `/api/plugins/spendsense/health`, and the migrated rows/settings read
   back identically. The legacy `plugin-data/spend-sense/` directory is
   still present and untouched; no `spend-sense` plugin is enabled
   alongside `spendsense` at any point.
4. Desktop side (manual, Stage 11 surfaces): seed the Desktop app's local
   storage with `hermes.plugin.spend-sense.*` keys (ledger + one
   preference), launch the new Desktop plugin once, and confirm the
   history/preference appear under the new namespace while the legacy keys
   remain; seed a conflicting `hermes.plugin.spendsense.*` key first in a
   second case and confirm nothing is overwritten. A legacy
   `#/spend-sense` hash must land on `/spendsense`.
5. Rollback: rollback returns both stores to their pre-migration state.
   First preserve the new stores (copy `plugin-data/spendsense/` aside;
   fresh cold Desktop copy), then reinstall `$PREV` as `spend-sense`
   (Stage 8 shape); backend data reads from the untouched legacy directory
   with no restore step, and Desktop data resumes from the retained legacy
   keys. Records made under `spendsense` after migration remain only in
   the preserved new stores and are not carried back automatically —
   confirm one such record exists in the preserved copy and is absent
   from the legacy store after rollback. Retained-copy rollback requires
   the copies intact: erasing usage also erases the legacy backend copy,
   and resetting preferences removes matching legacy preference keys, so
   exact recovery after either needs the pre-upgrade backups and an
   explicit restore decision (verify that qualification in the docs).

Pass criteria: copy verified equivalent, refusals change nothing, no
duplicate collectors at any point, rollback needs no data restore and
returns both stores to their pre-migration state.

## Stage 9 — Captured-data deletion scope

On a seeded isolated home (server running), snapshot the whole
`$HERMES_HOME` tree (hashes per file, excluding volatile runtime state:
installs, logs, caches, sessions, locks, WAL sidecars):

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

1. POSIX homes: the Hermes home and `plugin-data/spendsense/` must be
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
2. Confirm the SpendSense sidebar entry, status-bar chip and live session
   pane, the pairing state in Settings diagnostics (revision, contract,
   digest vs the Stage 1 record), and one read pass over all nine tabs —
   Overview, Usage, Costs, Projects, Memberships, Reports, Model News,
   Settings and About & Support — without backend-read errors.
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
  the installed folder correctly uses the package name (`spendsense`):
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

- One directory per run, e.g. `$QA/evidence/<ver>/`, with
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

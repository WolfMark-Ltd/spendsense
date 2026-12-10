# Release and update checklist

Current source declares `0.6.85`. Whether any given version has actually
been published is determined by [GitHub Releases](https://github.com/WolfMark-Ltd/spendsense/releases):
the declared source version may be newer than the latest published release.
Do not describe a source version as released unless a matching release
exists there. A release, catalogue submission and
any production installation require separate authorisation. SpendSense is an
independent WolfMark Ltd community plugin, not an official Nous Research
product, and it is not yet admitted to the Hermes Plugin Catalog — do not
advertise catalogue installation (`hermes plugins install spend-sense`) until
admission is confirmed.

1. Review the exact commit, its dependencies, licences, privacy disclosures and
   changes to persistent data. Keep the existing plugin ID and route unless a
   tested migration has been explicitly agreed.
2. Run the Python, browserless Node and Chromium suites in README and validate that exact commit with
   `hermes plugins validate /path/to/plugin --install-deps`. Review every warning.
3. On an isolated Hermes profile, test both Desktop and backend together, including
   install, restart, upgrade, rollback, network behaviour and account changes.
   Exercise multiple gateways, profile switches and return to the same gateway,
   including pending reads, writes and usage events. Keep test data synthetic.
   Follow the repeatable procedure in
   [release verification](docs/release-verification.md), and walk the public
   install guidance in [README](README.md#installation) and the
   [quick start](docs/quickstart.md#install-from-hermes-desktop) against the
   exact commit — every command, tab name, retention claim and financial term
   must match current source (nine tabs plus sidebar, status-bar chip and live
   pane; dual backend/Desktop stores; 180-day backend retention with the
   older-host idle caveat). Reviewer evidence belongs in the PR, not in public
   docs.
4. Document compatibility and back up relevant plugin data before an authorised
   upgrade. Confirm a tested recovery path before replacing an installation.
   Verify the actual installed Desktop bytes against the approved source and
   the live backend's expected Desktop SHA-256. Identify the process serving
   Desktop's API, restart its owner and check its running revision and contract.
   A requested pin, matching version labels or a successful gateway restart alone
   does not prove that both live components have updated. Confirm existing usage
   history, saved settings and navigation using the
   [troubleshooting acceptance checks](docs/troubleshooting.md#check-the-repair-before-calling-it-complete).
5. For catalogue admission, follow the current Hermes submission documentation,
   including a full commit SHA, accurate disclosures and UI screenshots. Catalogue
   updates require a newly reviewed pin. Do not submit until authorised, and do
   not advertise catalogue installation until admission is confirmed. Note the
   validator currently reports `ok: true` with a catalogue Rule 9 warning about
   private Hermes imports (`agent.account_usage._USAGE_FETCHERS` and
   `hermes_cli.models_pricing` in `discovery.py` / `provider_native.py`).
   Rule 11 is the second blocker: `discovery.py` parses Hermes' local
   `auth.json` directly in memory to derive credential-slot counts (only
   provider families, route slugs and counts/presence leave that function;
   credential values are never returned, logged, or written to any
   SpendSense store), but catalogue rules prohibit direct credential-store
   file access, so a supported secret-free slot-count interface is required.
   Resolving both blockers through supported Hermes APIs is upstream-dependent
   work and blocks any claim of catalogue readiness, independent of
   documentation. This disclosure must stay until the code no longer needs it.
   Review every validator warning on the exact commit; a warning-free run on
   one Hermes build does not prove admission.

At release cut (separate from merging source): publish the GitHub release for
the exact declared version. Publication-state wording in these documents
deliberately points to the GitHub Releases page instead of hard-coding a
latest-release version, so no follow-up documentation commit should be needed
for that wording alone — still re-check that no line claims a release that
does not exist. Add
native screenshots of the validated build only after redaction review; any
synthetic-data screenshots already in the tree must stay labelled as synthetic
demo data, never presented as a live account. Re-run the
[link and claim checks](docs/release-verification.md#evidence-handling) on the
final tree.

Do not ship private diagnostics, personal usage exports, credentials, databases,
local configuration or internal operational records. The logo and other brand
assets have separate terms in BRANDING.md.

## Release identity and the pairing contract

The current source declares `0.6.85` in `plugin.yaml`, `PLUGIN_VERSION`,
`dashboard/manifest.json`, `plugin_api.VERSION` and the README version badge.
PR #125 merged as `0.6.45`; PR #126 was cut from `0.6.44` main before that
merge and reused the number, so the release identity advanced to `0.6.46`
with no code change. `0.6.45` names the #125 release, `0.6.46` the metadata
correction, `0.6.47` the API-equivalent presentation change, `0.6.48` the
billing-kind fallback to membership arrangements, `0.6.49` the expenditure
card on the Costs evidence grid, `0.6.50` the user-actionable-only
attention list and `0.6.51` the engineering-review remediation (PR #132).
The coordinated WP40 and Rule 62 corrections advance the source to `0.6.53`.
The bilingual FAQ corrections advance the source to `0.6.54`. The
launch-hardening wave advances from `0.6.54` by one patch for each of PRs
#139, #140, #141 and #142, with the bump landing in the final WP15
verification-procedure PR. The final WP59 catalogue-remediation PR wave advances
from `0.6.58` by one patch for each of the merged product PRs #143, #144 and #145;
the coordinated `0.6.61` identity lands only in final PR #145. The following
wave advances from `0.6.61` by one patch for each of the merged product PRs
#146, #147, #148, #149 and #150, plus this final WP61 PR #152; the coordinated
`0.6.67` identity lands only in final PR #152. The catch-up wave advances from
`0.6.67` by one patch for each of the merged product PRs #154, #138, #108, #155,
#159, #156, #164, #171, #172 and #173; the coordinated `0.6.77` identity lands in
this catch-up PR, which carries no functional change. The integrated acceptance
wave advances from `0.6.77` by one patch for each of the merged product PRs
#181, #184, #182, #183, #186, #189 and #192, plus this final alignment PR as
the eighth increment; the coordinated `0.6.85` identity lands only in this
alignment PR, which carries no functional change.
The UAT correction wave advances from `0.6.34` by one patch for each of
PRs #112, #113, #114 and #115, with the bump landing in the final Sidebar PR.
The coordinated release wave advances from `0.6.25` by one patch for each
of PRs #97 through #104, with the bump landing in the final WP31 PR; this
final correction PR (Costs nag-loop, erasure disclosure) advances to `0.6.34`.
The preceding wave advanced from `0.6.22` by one patch for each
of PR #94, PR #95 and the WP49 PR.
The wave advances from `0.6.9` by one patch for each of PRs #72, #73 and #74.
The preceding wave advanced from `0.6.7` to `0.6.9` for PRs #70 and #71.
Documentation-only merges do not change the declared version in their own PR;
the next alignment accounts for every PR merged since `0.6.85` (including this
launch-documentation PR) before any version is declared published.

To verify installed file identity and runtime compatibility, check the three facts
below alongside the version labels. Earlier builds shared `0.6.0`.

| Fact | Read it from | Proves |
| --- | --- | --- |
| Backend revision | `build.revision` in `GET /health` | which commit is running |
| Paired Desktop bundle | `build.desktop_sha256` in `GET /health` | which Desktop half belongs with it |
| Contract level | `API_CONTRACT` in `dashboard/plugin_api.py`, `REQUIRED_BACKEND_CONTRACT` in `desktop/plugin.js` | whether the two halves can work together |

`build.revision` is read from `.git/HEAD` — an install is a detached checkout — or
from the installer's own record when the tree carries no Git metadata. It is
`null` rather than guessed when neither exists. All three values are resolved when
the backend module is imported, so they describe the **running** build: a tree
replaced in place before the backend restarts keeps reporting the revision it
started from, which is the truthful answer and the reason to restart the backend
before reloading Desktop.

`build.desktop_sha256` is computed from `desktop/plugin.js` **in the installed
tree**, so it describes the half that commit shipped rather than a manifest that
could drift from it. The Desktop app cannot hash its own bundle. Compare this
value with the actual loaded file's SHA-256 and the approved source to verify
the pair across hosts.
Use the platform-specific commands and root-discovery guidance in
[advanced verification](docs/troubleshooting.md#verify-the-actual-files-and-running-build).

### The contract rule

1. Raise `API_CONTRACT` in the same commit as any backend change the UI depends
   on, and raise `REQUIRED_BACKEND_CONTRACT` in `desktop/plugin.js` with it.
2. Never raise `REQUIRED_BACKEND_CONTRACT` above `API_CONTRACT`: the revision that
   ships both halves must accept its own pair, and
   `test/compatibility.test.mjs` fails the build otherwise.
3. A backend that reports no `build` block reads as contract 1, so an older
   backend is detected on load rather than at the first failed write. An older UI
   against a newer backend ignores the added fields and degrades safely; that
   direction is deliberately not enforced.

### Install and roll back both halves or neither

`hermes plugins install` places the backend half only. The Desktop half is
reconciled into `desktop-plugins/` separately. Some Hermes builds retain an
existing copy whose recorded source mtime is not older than the package's, even
when the bytes differ. See [upstream PR #154773](https://github.com/NousResearch/hermes-agent/pull/154773).
This is a supported explanation for a stale UI, not a conclusively traced cause
without installation evidence. Check the actual Hermes build and installed bytes.

- Install the backend, reconcile the Desktop half, restart the process serving
  Desktop's API, then reload Desktop. A separate API service is not restarted by
  a gateway restart. Afterwards check `build` in `/health` and the installed
  bundle digest; matching version labels do not establish compatibility.
- A rollback restores the backend tree, the Desktop half and **only** the
  `spend-sense` entry of `.install-metadata.json`. `plugin-data` is replaced only
  when the older build cannot read it, and the outgoing copy is moved aside,
  never deleted. Installer clones are shallow: fetch the older pin into the
  installed tree (`git fetch origin <40-character SHA>`) before checking it
  out, or the checkout fails with `unable to read tree`.
- When the halves disagree, SpendSense shows a recovery block naming the backend
  revision, the contract found and required, the digest to compare and the two
  ways out. Membership, budget and usage data are untouched by a mismatch.

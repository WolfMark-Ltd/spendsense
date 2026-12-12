<!-- markdownlint-disable MD033 -->
<p align="center">
  <img src="assets/branding/spendsense-hermes-catalog-v4-1200x600.png" alt="SpendSense — a Hermes plugin by WolfMark" width="720" />
</p>

<p align="center">
  <a href="https://github.com/WolfMark-Ltd/spendsense/actions/workflows/ci.yml"><img src="https://github.com/WolfMark-Ltd/spendsense/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/Hermes-%3E%3D0.22.5-informational" alt="Requires Hermes 0.22.5 or newer" />
  <img src="https://img.shields.io/badge/License-GPL--3.0-blue.svg" alt="GPL-3.0 license" />
  <img src="https://img.shields.io/badge/version-0.7.4-informational" alt="Version 0.7.4" />
  <a href="https://coderabbit.ai"><img src="https://img.shields.io/coderabbit/prs/github/WolfMark-Ltd/spendsense?label=Reviewed%20by%20CodeRabbit&logo=coderabbit" alt="Reviewed by CodeRabbit" /></a>
  <a href="https://www.greptile.com/?utm_source=oss_badge&utm_medium=readme&utm_campaign=greptile_for_open_source"><img src="https://www.greptile.com/badge.svg" alt="Greptile: The War on Bugs" /></a>
  <a href="https://github.com/WolfMark-Ltd/spendsense"><img src="https://img.shields.io/github/stars/WolfMark-Ltd/spendsense?logo=github" alt="GitHub stars" /></a>
</p>

<h1 align="center">SpendSense</h1>

<p align="center"><strong>What you pay. What you use. What it's worth.</strong></p>

> **Independent community plugin by WolfMark Ltd — not an official Nous Research product.** SpendSense is open source (GPL-3.0) and installable today from [this GitHub repository](https://github.com/WolfMark-Ltd/spendsense). The version declared in this source tree is `0.7.4`. What has actually been published is listed on [GitHub Releases](https://github.com/WolfMark-Ltd/spendsense/releases) — the declared source version may be newer than the latest published release, so check that page before describing any version as released. SpendSense is not yet listed in the Hermes Plugin Catalog, so there is no catalogue installation to use yet. Installing from GitHub gets current source code: pin a full commit SHA for a known-good install, and follow the [quick-start guide](docs/quickstart.md). Back up your Hermes profile data before installing or upgrading. Found a bug or have an idea? [Open a GitHub issue](https://github.com/WolfMark-Ltd/spendsense/issues/new/choose). Maintainers: see [RELEASING.md](RELEASING.md).

## Overview

SpendSense is a Hermes plugin that shows what your AI usage is actually costing you. It records usage locally as it happens, prices it against published rates, and keeps your subscription plans, prepaid wallets, and API routes in one place — so you always know what you used, what your plan covered, and what the same work would have cost pay-as-you-go.

- **Live session view** — tokens, rates, cache performance, and estimated savings for the focused session, right inside Hermes Desktop.
- **Recorded ledger** — every eligible call timestamped and stored locally, independent of open sessions or restarts.
- **Plan truth** — declared fees and allowances next to observed usage, so renewals, downgrades, and cancellations are evidence-based.
- **Private by design** — no SpendSense account, no telemetry, and no usage upload to WolfMark. SpendSense keeps two separate local stores inside your own Hermes environment: the backend ledger on the Hermes gateway host and a Desktop ledger in Hermes Desktop's local storage on the Desktop machine. They do not sync. See [Privacy and network behaviour](#privacy-and-network-behaviour).

### Screenshots

Synthetic demo data rendered in the test harness — not captures of a live account. See [docs/screenshots](docs/screenshots/README.md) for provenance and the Projects capture.

<p align="center">
  <img src="docs/screenshots/overview-synthetic-1200-dark.png" alt="SpendSense Overview tab with synthetic demo data: recorded usage, estimated API expenditure, API-equivalent estimate and saved account fees cards, plus needs-attention and most-used models panels" width="640" />
  <img src="docs/screenshots/sidebar-synthetic-500-dark.png" alt="SpendSense live session pane with synthetic demo data: API-equivalent cost, prompt mix and cache-read benefit for the focused session" width="240" />
</p>

## Installation

First time installing? The [quick-start guide](docs/quickstart.md) walks through install, first figures, and recovery in one place. The reference details follow.

Old UI after an update, or a release compatibility warning? See [Troubleshooting](docs/troubleshooting.md) before changing your installation.

### Requirements

| Requirement | Detail |
| --- | --- |
| Hermes | `>= 0.22.5` (per the plugin manifest). Current source was validated with Hermes v0.23.5; newer Hermes builds can change plugin APIs, so check the release notes for the build you run |
| Profile | The Hermes profile to install for, with a backup of its SpendSense plugin data before you install or upgrade |

Desktop and backend components should be tested together. Backend analytics require the agent component to be active on the relevant Hermes profile.

### From Hermes Desktop (recommended)

Install from inside Hermes Desktop using the repository URL below. This places both halves in one step: the agent backend (hooks, ledger, API) into the connected backend, and the SpendSense UI into the app's local `desktop-plugins` folder — the UI half is what makes the sidebar entry appear.

- Repository: `https://github.com/WolfMark-Ltd/spendsense`
- Leave the commit pin empty for the latest code, or pin a validated SHA for a known-good install.
- Choose the profile to install for, then Install. Until catalogue admission the dialog warns the source is unverified — check the repository URL matches before proceeding.

The plugin identity is `spendsense` everywhere (backend ID, Desktop ID, installer preview and the `/spendsense` route), with `SpendSense` as the display name. Do not install it over an existing plugin without a verified backup. Upgrading an install that predates this unification (plugin ID `spend-sense`, route `/spend-sense`) needs the short migration in [Backup, upgrade and recovery](docs/quickstart.md#upgrading-a-pre-unification-install-spend-sense-id) — never run the old and new plugins at the same time.

### From the command line

For servers and headless setups:

```bash
hermes plugins install WolfMark-Ltd/spendsense
hermes plugins enable spendsense
```

To upgrade a command-line install, check first with the read-only `hermes plugins check-updates`, then apply with `hermes plugins update spendsense` — only from a verified backup of the profile's plugin data (see [Backup, upgrade and recovery](docs/quickstart.md#backup-upgrade-and-recovery)).

To validate a source tree before installing (recommended for exact-commit installs):

```bash
git clone https://github.com/WolfMark-Ltd/spendsense.git
hermes plugins validate ./spendsense --install-deps
```

Review every validation warning. Note the Desktop app loads its UI from its own local folder, so if your Desktop app runs on another machine, complete the install from inside the app instead.

SpendSense is **not yet admitted to the Hermes Plugin Catalog**, so do not use a catalogue install command (such as `hermes plugins install spendsense`) — install from GitHub as above until admission is confirmed. A catalogue listing, when it happens, will be pinned by commit SHA after review. See [RELEASING.md](RELEASING.md) for the release and catalogue-admission checklist.

### More than one machine?

SpendSense is local-first: each Hermes records only the usage it sees, and memberships and billing rules live with that install. If you run Hermes on several machines — a laptop and a server, for example — install SpendSense on each one you want accounted. There is no sync between installs; each holds its own ledger.

## Features

| Capability | What you get |
| --- | --- |
| **Live session view** | A Desktop chip and pane for the focused session: cost KPI, prompt-token composition, cache gauge with coverage, and a collapsible rate card. Five stable sections keep their positions across live refreshes, with methodology notes tucked into info popovers. |
| **Recorded ledger** | Eligible backend calls are timestamped and stored locally as they happen, so usage history does not depend on reopening an old session. |
| **Usage analytics** | Distribution by model and provider, usage over time, parent versus delegated (subagent) work, cache performance, token composition, and a sortable Model Explorer covering every model × route pair — including how much usage could not be priced. |
| **Costs in one place** | Declared membership fees sit alongside current cost estimates, with optional advanced rules for prepaid wallets, per-route allowances, and custom token rates. |
| **Projects** | Backend usage associated with the session workspace observed when each call completed, with per-project API-equivalent and estimated-expenditure figures, requests, tokens, cache figures and model/provider breakdowns in the Projects tab and in project Reports. Calls without an association stay **Unattributed**, and shared membership fees are never split across projects. Project association is explicitly scoped — it is not proof of the workspace a call started in. |
| **Subscription economics** | Monthly-equivalent fees compared with the API-equivalent value of usage attributed to each subscription, per currency, with renewal dates, a monthly trend and partial/unavailable states instead of misleading totals. Non-USD fees convert only with a dated rate you supply. |
| **Memberships** | Discover the provider accounts Hermes is configured for, confirm which plan each account is on, add fee overrides, and mark allowances as exhausted. On request, SpendSense can read account usage through Hermes itself to prefill plan hints and quota windows. Each card also shows allowance weather: cycle position, provider-reported consumption, and — for USD cost rules with reliable coverage — consumption pace with a projected exhaustion date. |
| **Reports** | Generate a local 7- or 30-day digest of usage, costs, fees and allowances as Markdown, then review, copy or save it. Nothing is scheduled, uploaded or sent anywhere. |
| **Model News** | New models, API price changes and subscription updates detected from your local catalogues, with API-equivalent impact estimates from your own usage — plus optional public SpendSense announcements. |
| **Offline-capable pricing** | No direct pricing calls of its own: Hermes' local models.dev pricing cache when available, with a bundled offline rate snapshot as fallback. |

## The problem

If you use more than one AI provider, the true cost of your usage is spread across places that never meet:

- A fixed subscription fee in one app.
- A prepaid balance or allowance in another.
- Pay-as-you-go API charges on a route you only use occasionally.
- Token counts inside Hermes that carry no price at all.

Provider dashboards show their own slice, after the fact. None of them answer the questions that matter while you work:

- What did this session cost — or what would it have cost at API rates?
- Is my subscription actually covering my usage, or am I paying for headroom I never use?
- Which model and route is eating my budget?
- Is prompt caching saving me money, or costing me a write premium?

SpendSense answers those from the usage Hermes already sees, on your own machine, without sending your usage anywhere.

## How it works

1. **Collect.** Hermes observer hooks (`post_api_request`, `post_auxiliary_call`, `api_request_error`) hand SpendSense accounting metadata for each call: provider, model, route, token buckets, outcome, timestamps and session identifiers. When Hermes supplies it, SpendSense also records the session workspace or repository path observed when the call completes, for project association. Prompts, responses and credentials are never recorded.
2. **Store locally — in two separate stores.** Backend calls go into a profile-scoped SQLite store (`usage.db`) in the gateway profile's plugin-data directory, alongside JSON sidecars for memberships, seats, entitlements, billing profiles, budgets and FX rates; these survive plugin upgrades. Separately, Hermes Desktop keeps its own `ledger.v2` record in the Desktop app's local storage on the Desktop machine, priced at capture time. The two stores never sync and need separate backups: if your Hermes gateway is a remote server, the backend store lives on that server, not on your laptop.
3. **Price.** Each recorded call is priced from the best available catalogue — Hermes' models.dev cache first, then the bundled snapshot. The Desktop ledger uses the rates captured at the time; backend analytics use the currently available catalogue. They are related, but they are not the same view and are not presented as one figure. Backend pricing never borrows a rate across providers (unmatched usage stays unpriced); Desktop capture may instead use a clearly labelled models.dev fallback rate from another provider when the serving provider has none, with the fallback source named in the pane.
4. **Present.** The Desktop plugin registers a live session pane, a status-bar chip, a sidebar entry and the full `/spendsense` page with nine tabs — Overview, Usage, Costs, Projects, Memberships, Reports, Model News, Settings and About & Support — rendered from the local backend. The core views need no network.

### Membership discovery

Memberships can mark an account **API Only**, or identify it as a subscription, prepaid credits, or not yet confirmed. API Only hides recurring membership fees from totals while retaining the saved plan and fee revisions for a later switch back. Prepaid top-ups are not recurring membership fees; configure any advanced cost rules separately in Costs. These choices do not change recorded usage or model pricing.

Back up the profile's SpendSense plugin data before upgrading. Releases older than 0.6.0 may not recognise membership fields; restoring a compatible pre-upgrade backup may be necessary, and edits made after that backup will not be present in it. If your existing install predates the `spendsense` identity unification (it shows as `spend-sense`), follow [Upgrading a pre-unification install](docs/quickstart.md#upgrading-a-pre-unification-install-spend-sense-id) instead of a plain update — the old and new plugins must never run at the same time.

Seat quantities are stored separately in `membership-seats.json`, and
route-to-account relationships in `membership-entitlements.json`, alongside
`memberships.json`, `billing-profiles.json`, `budgets.json` and `fx-rates.json`
in the profile's SpendSense plugin-data directory. Back up all of them together
with the plugin stopped; restore them together to the same profile with the
plugin stopped. If a file was absent when the backup was taken, it should also
be absent after restoration.
The Settings recovery clipboard export includes the raw `membership_store`,
`seat_history` and `route_entitlements` documents as well as the advanced rules
and budget guardrails; retain it securely.
To restore from it, save the `seat_history` JSON object as
`membership-seats.json` and the `route_entitlements` JSON object as
`membership-entitlements.json` beside the restored `memberships.json`. The rules
and budgets entries need reshaping before they can be saved as store files, and
billing defaults are not in the export — see the
[quick-start guide](docs/quickstart.md#backup-upgrade-and-recovery) for the exact
shapes. The clipboard export does not include either usage ledger or provider
credentials. The Desktop-recorded ledger lives outside the plugin-data directory
in Hermes Desktop's app-level storage and is covered by neither the directory
backup nor the export.

The preceding 0.6.0 membership store can still be read and edited after seats
are saved: it ignores the separate seat file and does not calculate seat totals.
After upgrading again, the newer version reads the saved seat history. Keep the
sidecar with the matching profile and membership data throughout a downgrade;
do not remove or replace it when using an older version. Version 0.6.0 cannot
clear the sidecar when it resets its own user data: if you reset or remove an
account while downgraded, handle the matching seat backup explicitly before
using the newer version again.

An unmerged earlier PR #30 test build stored seat revisions inside
`memberships.json`. Those test-build files are rejected rather than silently
migrated or overwritten. With the plugin stopped, make a copy of that file
and run `python scripts/recover-inline-seat-history.py COPY OUTPUT`, where
`OUTPUT` is a new file. The export leaves the source untouched and contains
`membership_store` and `seat_history` objects; save those objects as
`memberships.json` and `membership-seats.json` respectively to restore the
matching profile. Retain the original and back up all profile files first.
Do not overwrite a newer sidecar with an older recovery export.

Discovery parses Hermes' local `auth.json` credential pool in memory on the gateway host and derives only provider families, route slugs and configured-slot counts (credential presence) from it. Those derived counts and presence flags may appear in discovery/membership data; the credential values themselves are never returned, logged, or written to the usage ledger or any SpendSense store — they remain only in Hermes' own auth storage. (Directly parsing `auth.json` is catalogue Rule 11 territory: see Requirements and compatibility.) A slot proves an account is configured — not which plan it is on — so SpendSense suggests a plan where it can and asks you to confirm it. That human confirmation is deliberate: a wrong plan silently reprices every past month.

A user-triggered native usage read runs `hermes usage` for a provider. Hermes may then contact that provider using credentials Hermes manages.

### Four financial concepts, never summed

SpendSense keeps four different kinds of number apart, because adding them together would produce a confident, wrong total. The same distinction applies on every tab, in exports, and in the in-app Help & FAQ:

| Concept | What it is | What it is not |
| --- | --- | --- |
| **Saved account fees** | The effective recurring fee per account — your override, the confirmed plan price, a custom-plan price, or unit price × seats — kept in its own currency and billing period | A per-call charge or a verified provider invoice |
| **API Equivalent** (shown as *API-equivalent estimate*) | A comparison price: what your recorded tokens would cost at published pay-as-you-go API rates. It includes subscription-covered usage, so it answers "what would this have cost without the plan?" | Money you spent, an invoice, or cash saved |
| **Estimated API expenditure** | An estimate of billable usage outside confirmed paid memberships, in precedence order: a recorded provider debit reported for the call, else the provider's own effective rates, else catalogue rates. Subscription-included calls carry $0 expenditure; calls with no pricing basis stay unmeasured rather than being guessed. A failed call with no reported usage is unmeasured, not measured zero, unless the whole attempt carries explicit zero-usage evidence or an included/free billing rule covers it | Not necessarily your actual out-of-pocket spend: promotional credits, pre-purchased balances, account discounts and unrecorded billing terms can make cash paid differ from rate-based billable usage |
| **Actual provider charges** | Per-call billed debits explicitly supplied through Hermes/provider telemetry, where that evidence exists. The Overview card shows this label only when such evidence is present; otherwise it shows Estimated API expenditure, and **Not recorded** when neither exists | Never filled in with API-equivalent estimates |

Kept separate from all four: **provider-reported usage** (quota Hermes read from the provider — not an invoice), **metered / incremental cost** (allowance consumed, and extra cash beyond it under your rules — inferred, not provider-confirmed billing), and the cache measures below.

Estimates are estimates. An API-equivalent figure is a comparison price, useful for judging whether a plan is worth keeping — it is not a provider invoice, and SpendSense never presents it as one. New to these terms? The [quick-start guide](docs/quickstart.md#four-financial-concepts-never-summed) explains the four concepts and the cache measures in plain language.

Unpriced usage is reported as unpriced. Unknown is never shown as zero, and known free usage is never mixed into a priced subtotal as if it were priced.

**Cache measures.** *Cache-read benefit* is the API-equivalent difference between full input pricing and cache-read pricing for recorded reads, before write costs. *Theoretical net savings* subtracts cache-write premiums too, and is shown only as a measured subtotal where write counts and write rates allow it; a missing write price or unreported write count is named as the reason rather than silently assumed. Neither is a refund, a billing credit, or cash saved. See [Cache reporting and provenance](#cache-reporting-and-provenance).

## Why you need it

- **Renew, downgrade or cancel with evidence.** Compare what a plan covered against what the same usage would have cost at API rates before the next fee leaves your account.
- **Spot the expensive route early.** Model × route analytics show which combination is driving tokens and cost, including delegated subagent work that is easy to miss in a session view.
- **Use allowances deliberately.** Per-model and shared allowances, prepaid wallets and manual exhaustion marks show what is left — inferred from your rules, and labelled as inferred.
- **Trust the cache numbers.** Cache hit rate is weighted across calls with known cache activity, and cache economics are shown as a theoretical comparison, not a billing credit.
- **Keep your data.** Everything is local-first, in two unsynced stores inside your own Hermes environment (gateway host and Desktop machine). There is no SpendSense account, no telemetry and no usage upload.

## Privacy and network behaviour

SpendSense has no account of its own, sends no telemetry, and never uploads your usage history to WolfMark. It keeps **two separate local stores** inside your own Hermes environment, which do not sync:

- **Backend store (gateway host).** A profile-scoped SQLite ledger (`usage.db`) plus JSON sidecars in the profile's `plugin-data/spendsense/` directory. If your Hermes gateway runs on a remote server, this store lives on that server.
- **Desktop store (Desktop machine).** A `ledger.v2` record in Hermes Desktop's app-level local storage, holding the Desktop-recorded history priced at capture time. It is covered by neither the backend directory backup nor the Settings recovery export; see the [quick-start guide](docs/quickstart.md#backup-upgrade-and-recovery) for its cold-copy backup procedure.

What each store holds:

- The backend ledger records accounting metadata only: session/task/turn identifiers, provider, model and route, token buckets, outcome and timestamps — and, when Hermes supplies it, the session workspace or repository **path** observed when the call completed. Absolute paths can reveal your OS username and directory layout, and they appear in Projects details and in project report/CSV exports. Erasing captured backend usage removes those rows with the rest of the ledger. No prompts, responses or credentials are recorded in either store.
- Membership discovery parses Hermes' local `auth.json` in memory on the gateway host and derives only provider names, route slugs and credential-slot counts (credential presence) from it. Credential values are never returned, logged, or stored by SpendSense and are never written to the usage ledger — they remain only in Hermes' own auth storage. A slot count proves an account is configured — not which plan it is on. This direct `auth.json` parsing is disclosed as a current limitation: the Hermes Plugin Catalog prohibits direct credential-store file access (Rule 11), so catalogue admission depends on replacing it with a supported secret-free interface (see Requirements and compatibility).
- A user-triggered account read runs `hermes usage` through Hermes itself; Hermes may then contact that provider using credentials Hermes manages. Nothing is polled in the background.

Network behaviour:

- SpendSense makes no direct HTTP pricing requests. Automatic Hermes model-options refresh is off by default; when enabled, Hermes may refresh public models.dev metadata or contact configured providers using credentials Hermes manages.
- Model News snapshots your local Hermes pricing cache and bundled plan catalogue to detect newly listed models and rate changes. The first snapshot is a baseline, not news. Nothing is uploaded for local detection; everything works offline.
- SpendSense Live Updates (Settings, off by default) downloads public Model News and subscription-plan JSON feeds over HTTPS when enabled. Requests contain no user IDs, accounts, credentials, model lists, usage totals or tracking tokens; the source IP is visible to the service, and anonymous aggregate request statistics may be produced. On a remote Hermes host, that host makes the request. Disabling Live Updates stops future requests; already-downloaded feed data and locally stored memberships remain available offline. See the public [Model News feed contract](news-feed/README.md) and [plans feed contract](plans-feed/README.md) for endpoints and schemas.

Retention and deletion:

- Backend call rows are retained for **180 days**. Expired rows are pruned at startup, when new calls are recorded (every 500 recorded calls, or immediately on the next recorded call once the oldest row is past 180 days), and — on hosts that expose Hermes idle maintenance — every six hours while idle. Reading or reporting never prunes, so on a host without that idle API an idle store keeps expired rows on disk until the next startup or recorded call. Settings can erase the captured backend ledger at any time.
- The Desktop ledger keeps up to 400 calendar days of per-day buckets and per-session totals, up to 2,000 session snapshots (30-day TTL) and up to 1,000 sessions. If the stored Desktop ledger is malformed, SpendSense pauses Desktop recording and shows the paused/blocked state in Settings diagnostics rather than overwriting it; restore a known-good cold copy or seek support — do not clear Desktop storage to "fix" it.
- Settings can clear your Memberships, route entitlement relationships, budgets and advanced billing rules for the current profile. A separate, explicitly confirmed action erases the captured backend usage ledger and its reconciliation baseline; Memberships, plans, fees, billing rules, budgets, FX rates, news and display preferences stay, and the Desktop ledger is not touched. Hermes data, provider credentials and catalogues are left untouched by both actions.

## Requirements and compatibility

- Hermes `>= 0.22.5`, per the plugin manifest (`requires_hermes`). Current source (version `0.7.4`, Desktop/backend contract 5) was validated with Hermes v0.23.5, including `hermes plugins validate`; the validator currently warns about private Hermes imports (catalogue Rule 9: `agent.account_usage._USAGE_FETCHERS` and `hermes_cli.models_pricing`), and membership discovery still parses `auth.json` directly for credential-slot counts (catalogue Rule 11: no direct credential-store file access). Both blockers require supported Hermes APIs and are reasons catalogue admission cannot be claimed yet — see [RELEASING.md](RELEASING.md). Newer Hermes builds can change plugin APIs; pin a validated commit SHA and check release notes for the build you run.
- Desktop and backend components must be installed as a matched pair from the same revision and tested together. Backend analytics require the agent component to be active on the relevant Hermes profile. The pairing contract, mismatch behaviour and rollback are described in [RELEASING.md](RELEASING.md) and [Troubleshooting](docs/troubleshooting.md).
- Coverage depends on what Hermes supplies and what the plugin observed. Some provider and runtime paths report incomplete token, cache or classification evidence; SpendSense leaves those gaps unmeasured and names the reason instead of guessing. See [Upstream and provider limits](docs/troubleshooting.md#upstream-and-provider-limits).

## Budget guardrails

Set monthly limits for all usage, a provider route or a model × route in
**Settings**. Choose **estimated usage value** (catalogue-based, including
subscription usage) or **actual metered spending** (requires charge evidence).
The two measurements are never combined with one another, subscription fees or
allowances. Actual metered spending requires explicit per-call charge evidence;
where Hermes has not supplied it (the common case today), actual-spending limits
report unavailable rather than substituting an estimate.

A separate session/conversation **estimated usage-value** limit gives live amber
and red status-bar warnings. Overview shows the limits; Costs adds coverage,
7-day/30-day burn rates, cycle-end projection, budget runway and a possible breach
date when there is sufficient evidence. Thresholds default to 50%, 80% and 100%.
Partial pricing shows a known subtotal and cannot produce an “on track” verdict
or forecast. All limits are advisory and local; no agent call is blocked.

See [the accounting, API and compatibility notes](design/budget-guardrails.md).

## Development

Run the Python tests from a virtual environment — never system Python (on macOS, system pip is blocked by PEP 668, so install into the project environment instead):

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-ci.txt
.venv/bin/python scripts/managed-tests.py python
```

The pinned test requirements include the API-test dependencies and
`cmarkgfm`, which the rendered Markdown regressions use. With
[uv](https://docs.astral.sh/uv/) instead: `uv venv .venv && uv pip install --python .venv/bin/python -r requirements-ci.txt`, then run the tests as above.

The UI test harness requires Node.js 22.22.2 or later on the 22.x line, 24.15.0
or later on the 24.x line, or 26.0.0 or later. These minimums come from jsdom 31
and are enforced by npm during `npm ci --prefix test/harness`. Then run the
browserless JavaScript checks during development:

```bash
SPENDSENSE_PYTHON=.venv/bin/python bash scripts/node-tests.sh browserless
```

Run Chromium acceptance separately on a test machine with Chrome/Chromium installed, or use the hosted PR checks. Do not run this suite on the production VPS:

```bash
bash scripts/node-tests.sh browser
```

The browser command runs one test file at a time and fails if Chromium is missing or any expected case is skipped. Screenshots are opt-in via the relevant suite's environment variable. Both commands verify per-file completion, not just Node's exit status. When adding a file or changing its test count, update the inventory in `scripts/node-tests.mjs`.

The shell wrapper uses Python 3.9+ alongside Node. Set `SPENDSENSE_PYTHON` to
select a different Python interpreter, or use the Python entry point directly
(including on Windows for Python tests):

```bash
python3 scripts/managed-tests.py browserless node-runner.test.mjs
.venv/bin/python scripts/managed-tests.py python test_test_guard.py
.venv/bin/python scripts/managed-tests.py all
```

`all` includes Chromium acceptance. Only use it on a test machine. Agents
should use these managed commands for both full and focused runs. The OS lock
is shared across worktrees under the same user account on the same host.
Contending invocations fail immediately. Builds and lint commands can continue
independently. Raw `node --test` and `python -m unittest` bypass this guard and
its cleanup and reporting checks.

Each test file or Python suite has a five-minute deadline. Ctrl-C or TERM stops the current
run. On macOS and Linux, the supervisor sends TERM and then KILL if necessary,
and checks that the owned groups have no live members. On macOS the supervisor
verifies liveness against the process table, which distinguishes an unreaped
zombie from a live member. Shared Chromium launches
publish their detached group before the browser can start. Nested supervisors
publish their registries before launching workers so the outer supervisor can
verify their groups even if an intermediate worker dies. Legacy browser tests
are supervised through their inherited group. Processes that independently
leave a group without registering, including platform-specific browser helpers,
are outside this guarantee. On Windows the managed Python runner uses a Job
Object, releases its startup gate only after assignment, and checks that the job
is empty after termination. The shared Chromium lifecycle uses a nested job
to verify its own descendants independently, and forced termination is
reported as a failure. Windows CI exercises that lifecycle with real child
processes. Native Windows Chromium layout acceptance is outside CI.

The OS releases the advisory lock on owner exit. If cleanup is incomplete or the
supervisor dies during a run, the persistent `active-run` marker blocks new
runs pending inspection. It points to the directory containing the worker ID and any registered
group IDs. Check that both the worker and its owned groups have stopped before
removing the marker. Do not signal a stale PID solely from an old record. Leave
the advisory lock file in place. POSIX supervisor SIGKILL or system failure can
bypass cleanup. Windows enables kill-on-close for assigned job members, but an
abruptly killed supervisor cannot report verification. These mechanisms do not
cap memory or CPU, contain unmanaged commands, or protect against separate user
accounts running tests concurrently.

Some API tests need FastAPI and HTTPX (installed above) and are skipped without them. Hermes catalogue admission additionally requires `hermes plugins validate /path/to/plugin --install-deps` on the exact commit.

Do not run integration tests against production data.

## Support

- Questions, bugs and feature requests: [GitHub issues](https://github.com/WolfMark-Ltd/spendsense/issues).
- Release notes: [GitHub Releases](https://github.com/WolfMark-Ltd/spendsense/releases).
- Product support: [Contact WolfMark](https://wolfmark.co.uk/contact).

## Attribution and licence

SpendSense is built by WolfMark Ltd and derived from [Token & Cost Meter](https://github.com/IT-dreamer/token-cost-meter) by AFei (IT-dreamer), originally licensed under Apache-2.0. The combined SpendSense software distribution is licensed under GPL-3.0. That project licence does not replace the original Apache-2.0 licence or attribution for the upstream component. Both licence texts and applicable notices are included in this repository. See [LICENSE](LICENSE), [NOTICE](NOTICE) and [Apache-2.0](licenses/Apache-2.0.txt).

The [branding assets](BRANDING.md) have separate terms. Screenshots in this repository use synthetic demo data rendered in the test harness — they are not captures of a live account — and are labelled as such where they appear. Native screenshots of a validated build are added at release cut, after redaction review.

### Cache reporting and provenance

Cache hit rate is cache-read prompt tokens divided by covered prompt tokens (fresh input, cache reads and cache writes). Nerd Mode uses timestamped backend calls in the chosen period and filters; the live pane uses the current Desktop conversation. Coverage shows how much of each scope has usable cache information. Gateway percentages rounded by Hermes are reconstructed estimates. Unknown and older data are not silently treated as confirmed zeroes.

Hermes v0.22.5 normalises absent provider cache fields to zero before sending its plugin hook and removes raw usage from the hook payload. A zero-read/zero-write hook record therefore cannot prove a cache miss. As an optional upstream enhancement, Hermes could provide, for each cache-read and cache-write counter, an explicit presence/provenance indicator (including confirmed zero versus missing), plus the exact canonical token counts. SpendSense needs only these accounting fields and would not need prompts, responses or credentials. Historical records cannot be retrospectively disambiguated.

Desktop CSV exports retain `cache_saved_usd` as the legacy gross cache-read savings field for compatibility. The separate `net_cache_savings_usd` field includes cache-write premiums and is blank when a complete net value is unavailable; the export keeps that stricter complete-value contract even though the pane shows a measured subtotal.

Theoretical net savings compare covered prompt tokens at uncached input prices with their fresh, cache-read and cache-write prices; cache writes may create a net premium. They are not a refund or invoice. The sidebar gauge and the ledger totals show the measured subtotal — the prompt tokens whose cache split and rates are known — together with the share of prompt tokens it covers. When nothing can be measured, the pane names the reason (no cache evidence, no rate for the route, tiered pricing not modelled, cache-write price missing, cache split not reported) rather than showing a bare dash. A cache-write figure reconstructed from Hermes's rounded hit percentage, on a route that publishes no write price, is valued at the input rate — the same convention the cost estimate uses. That substitution omits any write premium, so a route that charges one would have its theoretical saving overstated by that premium, and a route charging less than input for writes would be understated; the figure is exact only against the card the pane displays, which prices writes at the input rate too. It is not a general guarantee that a missing write price cannot overstate savings: it holds for this ledger because the affected routes record no cache writes at all. A provider-reported cache write still requires its published price, and a provider-reported zero is a measurement rather than missing evidence — the pane says "no cache evidence" for the latter instead of pricing it at zero. Nerd Mode shows the same covered-call subtotal and its coverage. Desktop gateway counters and backend per-call events have different timing and attribution, and rates may differ by source or time; figures should be compared only for the same calls and pricing assumptions.

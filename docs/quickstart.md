# SpendSense quick start

Get from zero to your first usage reading in about fifteen minutes. This guide covers installing SpendSense from Hermes Desktop, confirming it works, reading your first figures, and keeping your data safe.

SpendSense is an independent open-source plugin by WolfMark Ltd (not an official Nous Research product). Current source is version `0.8.0` and is installable from [GitHub](https://github.com/WolfMark-Ltd/spendsense); what has actually been published is listed on [GitHub Releases](https://github.com/WolfMark-Ltd/spendsense/releases) (the declared source version may be newer than the latest published release), and it is not yet listed in the Hermes Plugin Catalog. Back up your Hermes profile data before installing or upgrading, and report problems as [GitHub issues](https://github.com/WolfMark-Ltd/spendsense/issues/new/choose).

## Before you install

| Requirement | Detail |
| --- | --- |
| Hermes | `>= 0.22.5`, per the plugin manifest. Current source was validated with Hermes v0.23.5. |
| Profile | The Hermes profile to install for, connected in Hermes Desktop. |
| Backup | A backup of the profile's SpendSense data, with the plugin stopped (see [Back up](#backup-upgrade-and-recovery)). Back up the backend store and the Desktop ledger separately — they are different stores. |

SpendSense is local-first: each Hermes install records only the usage it sees, and there is no sync between machines or between its two stores. Install it on each machine you want accounted.

macOS and Windows users follow the same Desktop steps below. Exact dialog wording varies between Hermes builds, so treat the wording here as indicative and favour the checks in [Confirm both halves installed](#confirm-both-halves-installed).

## Install from Hermes Desktop

This is the recommended route. One install places both halves: the agent backend (hooks, ledger, API) into the connected backend, and the SpendSense UI into the app's local `desktop-plugins` folder.

1. Open Hermes Desktop and connect to the backend you want to measure.
2. Open plugin installation and enter this repository URL: `https://github.com/WolfMark-Ltd/spendsense`
3. Open the chosen release on [GitHub Releases](https://github.com/WolfMark-Ltd/spendsense/releases), follow its commit link and paste the full 40-character SHA into the commit pin field.
4. Choose the profile to install for, then Install.

For servers and headless setups, the [README](../README.md#from-the-command-line) has command-line instructions. The command-line install places the backend half; Hermes reconciles the Desktop half into `desktop-plugins/` separately. If your Desktop app runs on another machine than the backend, complete the install from inside the app: the Desktop UI loads from the app's own local folder. Until SpendSense is admitted to the Hermes Plugin Catalog, always install from the GitHub repository above — not by the catalogue name `spendsense`.

### The unverified-source warning

Until SpendSense is admitted to the Hermes catalogue, the install dialog warns that the source is unverified. This is expected. Before proceeding, check the repository URL matches exactly:

`https://github.com/WolfMark-Ltd/spendsense`

Do not proceed if the URL differs.

## Confirm both halves installed

SpendSense has two components, and the install is only complete when both are in place:

- **Desktop UI half** — a **SpendSense** entry appears in the sidebar, with a status-bar chip and a side pane. Opening the entry loads the full page.
- **Agent backend half** — the page can read backend usage. Open SpendSense and check the Overview: figures, or the "No backend calls recorded in the last 30 days" empty state, prove the backend API answers on this profile. That empty state alone does not prove recording works.

If you see **"The SpendSense backend is not reachable"** or **"Backend usage could not be read for this connection"**, the UI half is working but the backend half is not active on the connected profile. See [If something goes wrong](#if-something-goes-wrong).

To prove recording works, use Hermes for a genuine task on this profile, then return to Overview → Most-used models. That ranking counts recorded backend calls only: model rows with call counts mean the collector is writing. Still empty after real usage means recording is not happening — check you are on the installed profile, then report it.

Settings → Diagnostics also reports the live backend revision, contract and expected Desktop digest. An unauthenticated request to `/api/plugins/spendsense/health` returns `401 Unauthorized` or redirects to login, depending on host configuration — either is Hermes' normal authentication gate, not a SpendSense fault. Pairing details are covered in [Troubleshooting](troubleshooting.md#advanced-verification-and-repair).

Note: the dashboard web view intentionally shows only "Open SpendSense in Hermes Desktop to view your usage." The full interface is the Desktop plugin.

## Open SpendSense and find your way

Open the **SpendSense** sidebar entry. The page has nine tabs, plus the always-visible Desktop integrations around it — a status-bar chip, a live session pane for the focused conversation, and the sidebar entry itself:

| Tab | What it answers |
| --- | --- |
| Overview | Recorded usage, API-equivalent estimate, charges or estimated expenditure, and saved fees — plus what needs attention. |
| Usage | Which models and routes drove tokens and cost, with cache figures and a sortable Model Explorer? |
| Costs | Saved fees, allowances, wallets, estimated expenditure evidence and custom rules in one place. |
| Projects | How is backend usage associated with my session workspaces or repositories? Unattributed usage stays separate. |
| Memberships | Which plan is each provider account on, and what fee is saved for it? |
| Reports | A local 7- or 30-day Markdown digest, plus per-project reports. |
| Model News | New models and price changes detected locally, plus optional public announcements. |
| Settings | Budgets, pricing, updates, billing, display, recovery and diagnostics. |
| About & Support | Help & FAQ, product information and supporting WolfMark. |

The sixty-second tour: **Overview** for the headline figures, **Usage** for the model × route breakdown, **Memberships** to confirm your plans, **Projects** to see workspace association, and **Settings** when you need the recovery export. The in-app Help & FAQ (About & Support) explains the financial terms and known upstream limits in plain language.

## Connect to the right profile

Backend analytics come from the profile the agent component is active on. Each profile keeps its own ledger, memberships and billing rules, and there is no cross-profile view. If your backend figures look empty or stale, make sure Desktop is connected to the same profile you installed for; switching gateway or profile gives backend analytics a fresh scope.

One exception: the Overview Desktop monthly figure is not profile-scoped. The Desktop ledger is one app-level store whose buckets are keyed per profile, but the monthly figure totals every profile in it — after using two profiles it shows combined history, not just the current connection. Separate machines still stay separate.

## Read your first figures

Open **Overview**. It shows four headline figures that answer different questions:

| Figure | What it tells you |
| --- | --- |
| Recorded usage · API-equivalent, this month | Desktop-recorded tokens priced at capture. |
| Actual provider charges **or** Estimated API expenditure · 30 days | The card shows **Actual provider charges** only when per-call billed debits were supplied; otherwise it shows **Estimated API expenditure** — estimated billable usage outside confirmed paid memberships. When neither exists it says **Not recorded**. |
| API-equivalent estimate · backend, 30 days | Timestamped backend calls priced at current catalogue rates, including subscription-covered usage. |
| Saved account fees · by currency and billing period | Effective fees per account (overrides, catalogue or custom-plan prices). |

Two honest expectations for a first run:

- **The two API-equivalent figures will differ.** The Desktop ledger settles each call at the rate available when it was recorded; backend analytics re-price timestamped calls at today's catalogue. They are related views, not one figure.
- **The charges card is evidence-based.** SpendSense never fills Actual provider charges with an estimate. If Hermes supplied no per-call billed debits for the period, the card falls back to Estimated API expenditure, and to **Not recorded** when there is no expenditure basis either. That is deliberate, not a fault.

Then visit **Memberships** and confirm which plan each discovered account is on. Discovery only proves an account is configured — it cannot prove the plan — so your confirmation is what makes every later comparison trustworthy. Model News shows nothing until its second snapshot: the first is a baseline.

## Four financial concepts, never summed

New users trip on one idea, so here it is plainly:

- **Saved account fees** are the effective fee per account: your override where you set one, otherwise the confirmed plan's price — catalogue, your own custom-plan price, or catalogue unit price × saved seats for per-seat plans. None of these is a verified provider charge — catalogue prices can differ from the provider bill. Fees keep their own billing period and currency and are never converted without a dated FX rate you supply.
- **API Equivalent** (API-equivalent estimate) is a comparison price: what the same tokens would cost at published pay-as-you-go rates, including subscription-covered usage. It judges whether a plan is worth keeping. It is not money you spent.
- **Estimated API expenditure** estimates billable usage outside confirmed paid memberships: recorded provider debits first, else the provider's own effective rates, else catalogue rates. Subscription-covered calls carry $0 expenditure. It is **not necessarily your actual out-of-pocket spend** — credits, discounts and pre-paid terms can make cash paid differ.
- **Actual provider charges** are per-call billed debits explicitly supplied through Hermes/provider telemetry. Where that evidence is absent, SpendSense says **Not recorded** (or shows Estimated API expenditure) instead of presenting an estimate as a bill.

These are never added together. Kept apart from all four: provider-reported usage (quota Hermes read from the provider — not an invoice) and metered/incremental cost (allowance consumed under your rules). On cache: **cache-read benefit** is the API-equivalent value of recorded reads before write costs; **theoretical net savings** also subtracts write premiums, but only as a measured subtotal where write counts and rates are known. Neither is cash saved. The [README](../README.md#four-financial-concepts-never-summed) has the full table, and the in-app Help & FAQ repeats it in short form.

## When a value says Unknown, Partial or Not recorded

SpendSense never shows unknown as zero. Each label is an instruction:

| Label | Meaning | What to do |
| --- | --- | --- |
| Unknown | No evidence yet. | Use Hermes normally, then recheck. For fees, confirm the plan or add a fee override in Memberships. |
| Partial | A priced subtotal; some usage could not be priced. | Treat it as a minimum. Check Usage for the unpriced share and its reason (no rate, no cache evidence, tiered pricing). |
| Not recorded | The evidence does not exist for this period. | For actual charges, nothing to fix — Hermes supplied no per-call billed debits, so SpendSense shows an estimate or Not recorded rather than guessing. For backend usage, check you are on the installed profile. |

A dash means unknown or unavailable, never zero. Zeros appear only where recording genuinely observed nothing.

## CommandCode MOAT and Vercel Token Pass

In Memberships, discover accounts, select Subscription, choose the plan and save its effective date. Dates start at midnight UTC. A later change appends a dated selection. Use API only for ordinary pay-as-you-go. Costs shows the allowance, API-equivalent value and estimated expenditure separately. Fees retain their original payment period.

**CommandCode.** Choose MOAT independently of GOAT. The [membership](https://commandcode.ai/pricing) costs $10 monthly or $60 annually ($5 monthly equivalent) and includes no credits. Personal calls to the [inference endpoint](https://commandcode.ai/docs/moat) consume credits without allowance windows. On other endpoints a personal credit route needs evidence. An organisation charge never qualifies. A missing funding signal cannot demonstrate GOAT exhaustion.

The [member rate overlay](https://commandcode.ai/moat/models) starts on 30 December 2026 and has a one-month local review horizon. It covers selected GLM and DeepSeek text models. Missing prices use the catalogue estimate where available and carry a missing-rate flag. Stale prices remain labelled estimates. Gross saving uses the CommandCode catalogue value at report time less observed debit or estimated credit use. Net saving also subtracts the allocated fee. A top-up adds no second expense. The text hooks lack reliable image counts, sizes and image-specific token buckets. Image generation cannot be reconstructed from text counters.

**Vercel.** [Basic and Plus](https://vercel.com/docs/ai-gateway/token-pass) share one wallet per team, weighted by model. The $5 Basic pass permits 20% of the wallet in five hours from first use. The $20 Plus pass has no short window. For example, $10 of DeepSeek off-peak value and $20 of GLM 5.3 value each consume one full Basic five-hour window. DeepSeek always meters at off-peak rates even when the direct API equivalent doubles. The [legacy plan](https://vercel.com/changelog/token-pass-now-starts-at-5-for-up-to-100-in-tokens) has separate, unspecified terms.

Local replay can miss other team members, provider failovers, routing surcharges and activity outside retention. Check the Token Pass tab for actual balances. A successful standard-key fallback is metered separately. A restricted key can reject requests instead. Missing counters, an ambiguous boundary request or an unobserved prorated upgrade can leave the remaining allowance unknown. A provider debit overrides an estimate. Compare the same account, time range and request set when reconciling provider records.

## Enter or repair billing dates

Use the calendar in the effective-date fields, or focus the field to edit it
with the keyboard. For a recurring cycle, select a billing day from 1 to 31.
The cycle uses the last day in months shorter than the selected day.

If an advanced rule has an invalid stored billing day, find it in Settings
under Advanced billing rules. Select the correct day and save, or delete the
rule if it no longer applies. Cycle-dependent reports mark affected
calculations incomplete until the rule is corrected. Rules with valid dates
remain usable. If the invalid cycle is in a hand-edited defaults entry, repair
that entry in `billing-profiles.json`.

Stored days of 0, null or another non-numeric value now count as invalid and
must be repaired the same way. They were previously read as day 1; nothing is
silently reinterpreted any more, so check hand-edited files for such values
after upgrading.

## If something goes wrong

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Unverified-source warning | Expected until catalogue admission. | Verify the repository URL matches exactly, then proceed. |
| No sidebar entry after install | The UI half did not land. | Install from inside the Desktop app, especially if it runs on another machine than the backend. |
| Correct pin but older UI | The requested revision does not prove which UI file is loaded. | Follow [stale UI troubleshooting](troubleshooting.md#installer-shows-the-right-pin-but-desktop-shows-an-older-ui); keep existing storage. |
| “SpendSense halves are from different releases” | The UI and running backend do not meet the pairing contract. | Follow [compatibility troubleshooting](troubleshooting.md#spendsense-halves-are-from-different-releases), including identifying the API service to restart. |
| "The SpendSense backend is not reachable" | The backend half is not active on this connection. | Connect to the profile you installed for and confirm the agent component is enabled there. |
| "Backend usage could not be read" | The backend half is not active on this connection, or the read failed. | Check the profile first; if the profile is right, report it with the exact message. |
| Discovery finds nothing | No credential slots in this profile's Hermes auth storage. | Add the provider account in Hermes, then run discovery again. |
| Membership edit rejected as a conflict | Stale revision after a concurrent change. | Reload membership data, then retry. Nothing was written. |
| "…may have been saved, but the write could not be confirmed" | The change might already be persisted. | Reload, inspect the saved value, and only retry if your change is missing. |
| Store unreadable errors | A damaged local JSON store. | Stop the plugin and restore from backup; never let a tool overwrite the damaged file. |
| Install fails with "bitmap-ref-tips … is not readable" | The Hermes installer raced Git's temporary files while installing an older pin. The failed install is atomic — the previous install stays intact. | Make sure no other install is running, then retry the same pinned install once. Do not loosen file permissions to force it through. See [Upstream and provider limits](troubleshooting.md#upstream-and-provider-limits). |
| Desktop figures stop updating; Settings diagnostics show recording paused / writes blocked | The stored Desktop ledger failed validation, so SpendSense froze writes instead of overwriting history. | Do not clear Desktop storage. Restore your cold LevelDB copy (see [Back up](#backup-upgrade-and-recovery)) or report the diagnostics text, redacted. |

For anything else, open a [GitHub issue](https://github.com/WolfMark-Ltd/spendsense/issues/new/choose) with the Hermes version, the profile setup, and the exact message shown.

## Backup, upgrade and recovery

There are two stores to back up, separately. Neither syncs to the other, and neither backup substitutes for the other.

**Backend store (gateway host).** Profile data lives under the profile's plugin-data directory (`<hermes home>/plugin-data/spendsense/`) on the Hermes gateway host, which may be a remote server. (Installs predating the identity unification keep the same files under `plugin-data/spend-sense/` until migrated — see [Upgrading a pre-unification install](#upgrading-a-pre-unification-install-spend-sense-id).) Back it up **with the plugin stopped** (stop the backend serving that profile first, so `usage.db` and its WAL sidecars are consistent), and restore files together to the same profile — if a file was absent when the backup was taken, it should also be absent after restoration.

**Desktop ledger (Desktop machine).** The Desktop-recorded ledger (`ledger.v2`) lives in Hermes Desktop's app-level local storage (Electron LevelDB under the Desktop app's user-data directory), not in the plugin-data directory, and neither the directory backup above nor the Settings export below preserves it. Back it up cold:

1. Quit Hermes Desktop fully (Command-Q on macOS; Quit/Exit, including any tray instance, on Windows/Linux). Confirm the app has exited — do not copy while it is running.
2. Copy the **whole** Local Storage LevelDB directory for the Hermes app user-data location your build uses (find it from the app's diagnostics/logs; on macOS it is typically under `~/Library/Application Support/Hermes/Local Storage/leveldb/`). Copy all files together, including `.log` files; a partial copy is not a backup.
3. Keep the copy private: that directory holds the Desktop app's other local data as well as SpendSense history. Note the date, Hermes Desktop version and SpendSense version next to the copy.
4. To restore, quit Desktop fully again, replace that whole directory with the cold copy in the same user-data location, then reopen and check Settings diagnostics (recording active, writes enabled) and your Desktop history before changing anything. Restoring to a different OS user, app build or user-data location may not be recognised. **Warning:** replacing the whole directory rolls back *all* app-local data in it to the backup moment — including Hermes Desktop local data unrelated to SpendSense — not just the SpendSense ledger. Immediately before replacing it, take a fresh cold copy of the current directory (steps 1–2 above, while Desktop is fully quit) and keep both copies, so you can return to the pre-restore state if the older copy was the wrong one.

This cold-copy procedure was exercised in isolated recovery testing (snapshot → restore → history visible after restart). CSV exports are reports — nothing imports them back into either store.

| File | Contents | Back up? |
| --- | --- | --- |
| `usage.db` | Recorded per-call ledger with a 180-day retention window. | Yes |
| `memberships.json` | Plans, fee overrides, exhaustion marks. | Yes |
| `membership-seats.json` | Seat quantity history. | Yes |
| `membership-entitlements.json` | Route-to-account entitlement relationships. | Yes |
| `billing-profiles.json` | Advanced billing rules. | Yes |
| `budgets.json` | Budget guardrails and dismissals. | Yes |
| `fx-rates.json` | Dated FX rates you supplied. | Yes |
| `news-*.json`, `plans-feed-cache.json`, `monitoring-state.json` | Regenerable caches and settings. | Optional |

Two more safety nets:

- **Settings recovery export.** Settings can copy a JSON bundle to the clipboard. Three entries restore directly: `membership_store` as `memberships.json`, `seat_history` as `membership-seats.json`, `route_entitlements` as `membership-entitlements.json`. The other two need reshaping — never save them as-is: wrap `advanced_rules` as `{"version": 1, "profiles": <array>}`, and keep only `version`, `budgets` and `dismissals` from `budget_guardrails` (drop the `ok`/`rev` response fields). The export cannot restore billing defaults, FX rates, either usage ledger, or credentials. Retain it securely.
- **Settings reset.** Reset clears memberships, route entitlements, budgets and advanced rules for the current profile. Captured usage records, Hermes data, provider credentials and catalogues are left untouched.
- **Erase captured backend usage.** Settings offers a separate, explicitly confirmed erasure of the backend usage ledger (`usage.db`) and its reconciliation baseline. Memberships, plans, fees, billing rules, budgets, FX rates, news and display preferences stay. The Desktop-recorded ledger is separate and is not touched by this action. Expired rows are pruned at startup and when calls are recorded; hosts exposing Hermes idle maintenance also prune every six hours while idle. Hosts without that API may retain expired rows until startup or the next call. Erasure removes newer history on demand.

When upgrading a current (`spendsense`) install: back up **both** stores first (backend directory with the plugin stopped, and the cold Desktop LevelDB copy), and never install over an existing plugin without a verified backup. Install both halves from the same revision, restart the process serving Desktop's API, fully reopen Desktop, then confirm the pairing and history using [Troubleshooting](troubleshooting.md#check-the-repair-before-calling-it-complete). Releases older than 0.6.0 may not recognise newer membership fields, so keep the pre-upgrade backup until the new version is confirmed working; if you downgrade, restore the matching pre-upgrade files with the plugin stopped rather than mixing versions.

### Upgrading a pre-unification install (`spend-sense` ID)

Releases before the identity unification used plugin ID `spend-sense`, route `/spend-sense`, backend data in `plugin-data/spend-sense/`, and Desktop storage under the old ID. Current releases use `spendsense` for all of these (display name `SpendSense`). There is no in-place update across the rename: `hermes plugins update spend-sense` cannot become `spendsense`. Migrate deliberately, in this order:

1. **Back up both stores** exactly as above (backend directory with the plugin stopped; cold Desktop LevelDB copy with Desktop fully quit). Verify the backups — file lists and, for the backend, `PRAGMA quick_check` on `usage.db`.
2. **Stop the old plugin.** Disable/remove the `spend-sense` backend plugin on the gateway host and remove its Desktop folder (`desktop-plugins/spend-sense/`). The old and new plugins must never be enabled at the same time: two collectors would record every call twice, into two different stores.
3. **Copy the backend data** on the gateway host (backend still stopped), using the helper shipped with the new release — dry-run first, then apply:

   ```bash
   python3 scripts/migrate-identity.py --home <hermes-home>            # dry-run
   python3 scripts/migrate-identity.py --home <hermes-home> --apply    # copy + verify
   ```

   The helper copies `plugin-data/spend-sense/` to `plugin-data/spendsense/`, refuses to run if the destination already holds data, verifies every file hash and the SQLite row counts, and leaves the legacy directory untouched. On POSIX it creates the migrated directories owner-only (0700) with copied files at 0600. If it refuses because the destination exists, stop and reconcile by hand — never merge or overwrite.
4. **Install the new release** from the same revision for both halves (`spendsense`), restart the process serving Desktop's API, and fully reopen Desktop. The Desktop plugin copies its pre-unification local storage (ledger and preferences) into the new namespace on first load, but only when the new namespace is still empty; the old keys are retained. Old `/spend-sense` bookmarks and hashes redirect to `/spendsense` automatically.
5. **Verify before deleting anything:** Settings diagnostics show the expected revision/contract with no pairing mismatch; backend history, memberships, fees, budgets, billing rules and FX are present; Desktop-recorded history is visible; a new ordinary turn records exactly once. Keep the legacy backend directory and both backups until this passes.
6. **Rollback** (if verification fails): rollback returns **both** stores to their pre-migration state. First preserve the new stores: with everything stopped, copy `plugin-data/spendsense/` aside (timestamped) and take a fresh cold copy of the Desktop LevelDB directory. Then disable/remove `spendsense`, reinstall the previous `spend-sense` release, and restart/reopen as above. Backend data needs no restore — the legacy directory was never moved, so the old release reads it exactly as before migration. Desktop history likewise resumes from the retained pre-unification keys. Records made under `spendsense` after migration exist only in the preserved new stores: they are **not** carried back automatically (neither backend calls nor Desktop-only recordings are merged into the legacy stores). Restore the preserved new stores — or the fresh cold LevelDB copy — only by staying on, or returning to, the `spendsense` identity. This retained-copy rollback requires those copies to remain intact: erasing usage under `spendsense` also erases the legacy backend copy, and resetting display preferences removes the matching legacy preference keys. After such an erase or reset, exact pre-migration recovery requires the pre-upgrade backups and an explicit decision to restore deleted data. Deleting the copied `plugin-data/spendsense/` directory is only necessary once you have decided to stay on the old identity for good.

Fresh installs need none of this: they start directly under `spendsense`.

## Next steps

- [README](../README.md) — features, how recording and pricing work, privacy and retention.
- [Troubleshooting](troubleshooting.md) — pairing mismatches, stale UI, upstream limits and support reports.
- [Release checklist](../RELEASING.md) — release, pairing-contract and rollback procedure for maintainers.
- [Model News feed contract](../news-feed/README.md) and [plans feed contract](../plans-feed/README.md) — Live Updates disclosures.

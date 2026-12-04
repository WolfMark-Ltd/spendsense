# SpendSense quick start

Get from zero to your first usage reading in about fifteen minutes. This guide covers installing SpendSense from Hermes Desktop, confirming it works, reading your first figures, and keeping your data safe.

SpendSense is early-access software. Back up your Hermes profile data before installing or upgrading, and report problems as [GitHub issues](https://github.com/WolfMark-Ltd/spendsense/issues/new/choose).

## Before you install

| Requirement | Detail |
| --- | --- |
| Hermes | `>= 0.22.5`, per the plugin manifest. Newer builds are not yet verified. |
| Profile | An isolated Hermes profile for evaluation. |
| Backup | A backup of your Hermes profile data (see [Back up](#backup-upgrade-and-recovery)). |

SpendSense is local-first: each Hermes install records only the usage it sees, and there is no sync between machines. Install it on each machine you want accounted.

macOS and Windows users follow the same Desktop steps below. The automated test suites run on Linux and Windows, and the file locking supports both — but the Desktop install flow itself is still being verified on each platform, so treat exact dialog wording as indicative.

## Install from Hermes Desktop

This is the recommended route. One install places both halves: the agent backend (hooks, ledger, API) into the connected backend, and the SpendSense UI into the app's local `desktop-plugins` folder.

1. Open Hermes Desktop and connect to the backend you want to measure.
2. Open plugin installation and enter this repository URL: `https://github.com/WolfMark-Ltd/spendsense`
3. Leave the commit pin empty for the latest code, or pin a validated SHA for a known-good install.
4. Choose the profile to install for, then Install.

For servers and headless setups, the [README](../README.md#from-the-command-line) has command-line instructions. If your Desktop app runs on another machine than the backend, complete the install from inside the app: the Desktop UI loads from the app's own local folder.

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

Note: the dashboard web view intentionally shows only "Open SpendSense in Hermes Desktop to view your usage." The full interface is the Desktop plugin.

## Open SpendSense and find your way

Open the **SpendSense** sidebar entry. The page has eight tabs:

| Tab | What it answers |
| --- | --- |
| Overview | What did I use, what is it worth, what fees did I save, what needs attention? |
| Usage | Which models and routes drove tokens and cost? |
| Costs | Fees, allowances, wallets and custom rules in one place. |
| Memberships | Which plan is each provider account on? |
| Reports | A local 7- or 30-day Markdown digest. |
| Model News | New models and price changes detected locally. |
| Settings | Budgets, pricing, updates, billing, display, recovery and diagnostics. |
| About & Support | Help, product information and supporting WolfMark. |

The sixty-second tour: **Overview** for the headline figures, **Usage** for the model × route breakdown, **Memberships** to confirm your plans, and **Settings** when you need the recovery export.

## Connect to the right profile

Backend analytics come from the profile the agent component is active on. Each profile keeps its own ledger, memberships and billing rules, and there is no cross-profile view. If your backend figures look empty or stale, make sure Desktop is connected to the same profile you installed for; switching gateway or profile gives backend analytics a fresh scope.

One exception: the Overview Desktop monthly figure is not profile-scoped. The Desktop ledger is one app-level store whose buckets are keyed per profile, but the monthly figure totals every profile in it — after using two profiles it shows combined history, not just the current connection. Separate machines still stay separate.

## Read your first figures

Open **Overview**. It shows four headline figures that answer different questions:

| Figure | What it tells you |
| --- | --- |
| Recorded usage · API-equivalent, this month | Desktop-recorded tokens priced at capture. |
| API-equivalent estimate · backend, 30 days | Timestamped backend calls priced at current catalogue rates. |
| Actual provider charges · 30 days | What the provider billed. Currently **Not recorded** (see below). |
| Saved account fees · by currency and billing period | Effective fees per account (overrides, catalogue or custom-plan prices). |

Two honest expectations for a first run:

- **The two API-equivalent figures will differ.** The Desktop ledger settles each call at the rate available when it was recorded; backend analytics re-price timestamped calls at today's catalogue. They are related views, not one figure.
- **Actual provider charges says "Not recorded".** The current analytics endpoint carries no per-call actual-charge evidence, so SpendSense refuses to guess. This is deliberate, not a fault.

Then visit **Memberships** and confirm which plan each discovered account is on. Discovery only proves an account is configured — it cannot prove the plan — so your confirmation is what makes every later comparison trustworthy. Model News shows nothing until its second snapshot: the first is a baseline.

## Three money figures, never one total

New users trip on one idea, so here it is plainly:

- **API-equivalent cost** is a comparison price: what the same tokens would cost at published pay-as-you-go rates. It judges whether a plan is worth keeping. It is not money you spent.
- **Subscription fees** are the effective fee per account: your override where you set one, otherwise the confirmed plan's price — catalogue, your own custom-plan price, or catalogue unit price × saved seats for per-seat plans. None of these is a verified provider charge — catalogue prices can differ from the provider bill. Fees keep their own billing period and currency and are never converted.
- **Actual provider charges** are what the provider really billed. SpendSense does not have this evidence today, so it says **Not recorded** instead of presenting the API-equivalent figure as a bill.

These are never added together. A membership card also keeps provider-reported usage (quota Hermes read from the provider) apart from metered cost (allowance consumed under your rules). The [README](../README.md#four-figures-never-summed) has the full table.

## When a value says Unknown, Partial or Not recorded

SpendSense never shows unknown as zero. Each label is an instruction:

| Label | Meaning | What to do |
| --- | --- | --- |
| Unknown | No evidence yet. | Use Hermes normally, then recheck. For fees, confirm the plan or add a fee override in Memberships. |
| Partial | A priced subtotal; some usage could not be priced. | Treat it as a minimum. Check Usage for the unpriced share and its reason (no rate, no cache evidence, tiered pricing). |
| Not recorded | The hook evidence does not exist. | For actual charges, nothing to fix — the endpoint carries no charge evidence. For backend usage, check you are on the installed profile. |

A dash means unknown or unavailable, never zero. Zeros appear only where recording genuinely observed nothing.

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

For anything else, open a [GitHub issue](https://github.com/WolfMark-Ltd/spendsense/issues/new/choose) with the Hermes version, the profile setup, and the exact message shown.

## Backup, upgrade and recovery

Backend profile data lives under the profile's plugin-data directory (`<hermes home>/plugin-data/spend-sense/`). Back it up **with the plugin stopped**, and restore files together to the same profile — if a file was absent when the backup was taken, it should also be absent after restoration.

The Desktop-recorded ledger is not in that directory. It lives in Hermes Desktop's app-level storage, and neither the directory backup nor the Settings export below preserves it. There is no verified Desktop backup or restore procedure, so rebuilding or moving your Desktop installation may lose that capture-time history. (CSV exports are reports — nothing imports them back.)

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

When upgrading: back up first, keep the existing `spend-sense` plugin ID and `/spend-sense` route (changing them orphans stored data), and never install over an existing plugin without a verified backup. Releases older than 0.6.0 may not recognise newer membership fields, so keep the pre-upgrade backup until the new version is confirmed working.

## Next steps

- [README](../README.md) — features, how recording and pricing work, privacy.
- [Release checklist](../RELEASING.md) — what remains before formal release.
- [Model News feed contract](../news-feed/README.md) and [plans feed contract](../plans-feed/README.md) — Live Updates disclosures.

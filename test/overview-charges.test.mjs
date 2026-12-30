/**
 * Overview charge-coverage label: recorded debits keep the actual-charges
 * label only when every call is covered by debit evidence or a known
 * included-zero classification. A wallet-inferred included call is not
 * known coverage, so the card falls back to the estimate label.
 *
 * Setup once: npm ci --prefix test/harness
 * Run with:   bash scripts/node-tests.sh browserless
 */
import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { flat, loadPageHarness, translatorFor } from './render-harness.mjs'
import { overviewAccounts, overviewAnalytics, overviewBudgets, overviewEconomics, overviewHealth, overviewLedgerDays } from './overview-fixtures.mjs'

const harness = await loadPageHarness()
const { T, React, ReactDOMClient, QueryClientProvider, queryClient, i18nBackend, plugin, dom, flush } = harness

let analyticsPayload = null
plugin.register({
  rest: async path => {
    if (path === '/analytics?days=30') return analyticsPayload
    if (path === '/membership/accounts') {
      return { ok: true, accounts: overviewAccounts(), store: { loaded: true, error: '' }, notes: [] }
    }
    if (path === '/allowance/weather') return { ok: true, accounts: [] }
    if (path === '/economics/summary?days=30&trend_months=6') return overviewEconomics()
    if (path === '/budgets/status') return overviewBudgets()
    if (path === '/health') return overviewHealth(T.REQUIRED_BACKEND_CONTRACT)
    return { ok: true }
  },
  storage: { get: (_key, fallback) => fallback, set() {}, delete() {} },
  register() {}, registerMany() {}, onDispose() {}, onEvent: () => () => {},
  setTimeout: fn => { const timer = setTimeout(fn, 0); return () => clearTimeout(timer) },
  setInterval: () => () => {}, addEventListener: () => () => {},
  os: {}, pet: null, i18n: { register() {}, t: key => key },
})

const roots = []
const boot = async ({ reported } = {}) => {
  while (roots.length) {
    const previous = roots.pop()
    try { await React.act(async () => { previous.unmount() }) } catch { /* already gone */ }
  }
  queryClient.clear()
  T.$ledgerTab.set('overview')
  T.$infoOpen.set(null)
  T.$ledger.set({ ...T.emptyLedger(), days: overviewLedgerDays() })
  i18nBackend.t = translatorFor(T.I18N, 'en')
  analyticsPayload = {
    ...overviewAnalytics({ totals: { calls: 2 } }),
    billing: {
      metered_usd: 1, metered_calls: 2, metered_partial: false,
      evidence: { provider_reported: reported },
    },
  }
  const container = document.createElement('div')
  document.body.appendChild(container)
  const root = ReactDOMClient.createRoot(container)
  roots.push(root)
  await React.act(async () => {
    root.render(React.createElement(QueryClientProvider, { client: queryClient },
      React.createElement(T.OverviewPage)))
  })
  await flush()
  return container
}

after(() => {
  queryClient.clear()
  dom.window.close()
  harness.close()
})
test.afterEach(async () => {
  while (roots.length) {
    const root = roots.pop()
    try { await React.act(async () => { root.unmount() }) } catch { /* already gone */ }
  }
  queryClient.clear()
})

const chargesCard = container => {
  const card = container.querySelector('[data-kpi="actual-charges"]')
  assert.ok(card, 'the actual-charges card renders')
  return {
    label: flat(card.querySelector('.wm-kpi-eyebrow')?.textContent),
    figure: flat(card.querySelector('.wm-kpi-figure')?.textContent),
  }
}

test('Overview labels recorded charges only when coverage is known', async () => {
  // One $1 debit + one wallet-inferred included call: coverage is 1 of 2,
  // so the $1 shows as the metered estimate, never as actual charges.
  let container = await boot({ reported: { usd: 1, basis: 'confirmed', calls: 1, included_calls: 0, source: 'provider request history' } })
  let card = chargesCard(container)
  assert.equal(card.label, T.I18N.en.ovExpenditureLabel)
  assert.equal(card.figure, T.fmtUsd(1))

  // The same debit + one known included-zero call: coverage is 2 of 2 and
  // the recorded $1 keeps the actual provider charges label.
  container = await boot({ reported: { usd: 1, basis: 'confirmed', calls: 1, included_calls: 1, source: 'provider request history' } })
  card = chargesCard(container)
  assert.equal(card.label, T.I18N.en.ovChargesLabel)
  assert.equal(card.figure, T.fmtUsd(1))
})

test('Gateway figures separate dated plans and show available usage without qualifiers', async () => {
  const container = document.createElement('div')
  const root = ReactDOMClient.createRoot(container)
  roots.push(root)
  const generations = [
    { plan_id: 'vercel.token-pass-basic', effective_from: '2026-12-01', allowance_usd: 0.35, allowance_partial: true,
      windows: [{ label: '5h', used: null, known_used: 0.35, limit: 1, reset_at: 1800000000 }] },
    { plan_id: 'vercel.token-pass-plus', effective_from: '2026-12-25', allowance_usd: 1 }
  ]
  await React.act(async () => root.render(React.createElement(T.GatewayFigures, {
    entry: { generations }, accountLabel: 'Team A', t: translatorFor(T.I18N, 'en')
  })))
  const rows = [...container.querySelectorAll('.wm-method')].map(row => flat(row.textContent))
  assert.equal(rows.length, 2)
  assert.ok(rows.every(row => row.startsWith("Team A · ")))
  assert.match(rows[0], /Basic.*2026-12-01/)
  assert.match(rows[0], /5h \$0\.350 · Limit \$1/)
  assert.doesNotMatch(rows[0], /\$0\.350 \//)
  assert.match(rows[1], /Plus.*2026-12-25/)
  assert.doesNotMatch(rows.join(" "), /Partial|Unknown|Not recorded|estimated|≥|≈/i)
})

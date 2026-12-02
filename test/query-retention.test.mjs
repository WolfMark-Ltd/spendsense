/**
 * WP40 (F153/F154) — query retention across navigation and failed refreshes.
 *
 * Real React + real TanStack Query over a synthetic transport (see
 * test/render-harness.mjs): revisits must render cached same-scope data
 * immediately with no new requests; a failed background refresh must keep the
 * last good data with one concise stale notice and a retry; a failed first
 * read shows one concise alert with retry and neutral cards — never the raw
 * transport exception repeated on every card.
 *
 * Run with: ./scripts/node-tests.sh
 */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { flat, loadPageHarness, translatorFor } from './render-harness.mjs'

const lib = await loadPageHarness({
  extraExports: `export { host, $testConnectionId, $testProfile, $testGateway, __bumpActivation, __bumpActivationQuiet, gatewayActivationEpoch } from '@hermes/plugin-sdk'`,
})
const { plugin, T, React, ReactDOMClient, QueryClientProvider, queryClient, i18nBackend, __bumpActivation, __bumpActivationQuiet, $testConnectionId, $testProfile, $testGateway } = lib

const setLocale = locale => {
  i18nBackend.t = translatorFor(T.I18N, locale)
}
setLocale('en')

// --- controllable transport ----------------------------------------------
const calls = []
const failing = new Set()
const TRANSPORT_BOOM = "Error: Timed out connecting to Hermes backend after 30000ms"
plugin.register({
  rest: path => {
    calls.push(path)
    if (failing.has('all') || failing.has(path.split('?')[0])) {
      return Promise.reject(new Error(TRANSPORT_BOOM))
    }
    const reply = Promise.resolve().then(() => respond(path))
    const key = path.split('?')[0]
    const pending = holds.get(key) || (hold && key === hold.path ? hold.promise : null)
    if (pending) return pending.then(() => reply)
    return reply
  },
  storage: { get: (_k, d) => d, set() {}, delete() {} },
  register() {}, registerMany() {}, onDispose() {}, onEvent: () => () => {},
  setTimeout: fn => { const t = setTimeout(fn, 0); return () => clearTimeout(t) },
  setInterval: () => () => {},
  addEventListener: () => () => {},
  os: {}, pet: null, i18n: { register() {}, t: key => key },
})

const account = (id, extra = {}) => ({
  id, family: 'openai-codex', label: id, route_slugs: ['openai-codex'],
  billing_arrangement: 'subscription', plan_id: null, plan: null,
  fee: { basis: 'no_plan', effective: { amount: null } },
  quota: { windows: [] }, manual_exhaustions: [], fee_overrides: [],
  plan_choices: [], excluded_plans: [], rev: 'r1', route_entitlement_rev: 'route-r1', ...extra,
})

let econUsage = 12.34
let billedUsd = 48.5
let analyticsCalls = 50
let hold = null
const holds = new Map()
const STORE_A = 'a'.repeat(64)
const STORE_B = 'b'.repeat(64)
function respond(path) {
  if (path === '/health') return { ok: true, contract: 4, version: 'test', db_present: true, store_id: STORE_A }
  if (path === '/budgets/status') return { ok: true, budgets: [], statuses: [] }
  if (path.startsWith('/analytics')) return { ok: true, totals: { calls: analyticsCalls }, billing: {} }
  if (path === '/billing/summary') return { ok: true,
    billing: { metered_calls: 120, metered_usd: billedUsd, legacy_membership_arrangements_ignored: 0 },
    totals: { calls: 120, tokens: 999001, economics: { covered_calls: 100, excluded_calls: 0, coverage: 1, savings_basis: 'exact' } },
    window: { days: 30 }, scope: { window_days: 30 } }
  if (path.startsWith('/membership/accounts')) {
    return { ok: true, accounts: [account('retention-acct')], store: null, notes: [] }
  }
  if (path === '/membership/plans') return { ok: true, plans: [] }
  if (path === '/rates') return { ok: true, catalogue: { source: 'test', age_seconds: 60, stale: false } }
  if (path.startsWith('/economics/summary')) return { ok: true, groups: [], accounts: [],
    headline: { fees_window_by_currency: {}, usage_usd: econUsage, verdict: 'actual', status: 'ahead' } }
  if (path === '/membership/fx') return { ok: true, rates: [], rev: 'r1' }
  if (path.startsWith('/allowance/weather')) return { ok: true, accounts: [] }
  return { ok: true }
}

// --- mounting -------------------------------------------------------------
const flush = async (times = 12) => {
  await React.act(async () => {
    for (let i = 0; i < times; i += 1) await new Promise(resolve => setTimeout(resolve, 5))
  })
}
let root = null
let container = null
const boot = async (tab = 'costs', { fail = [], pending = null } = {}) => {
  if (root) {
    await React.act(async () => { root.unmount() })
    container.remove()
  }
  queryClient.clear()
  calls.length = 0
  failing.clear()
  holds.clear()
  hold = pending
  for (const path of fail) failing.add(path)
  econUsage = 12.34
  billedUsd = 48.5
  analyticsCalls = 50
  container = document.createElement('div')
  document.body.appendChild(container)
  root = ReactDOMClient.createRoot(container)
  await React.act(async () => {
    root.render(React.createElement(QueryClientProvider, { client: queryClient },
      React.createElement(T.LedgerPage)))
  })
  T.goLedgerTab(tab)
  await flush()
}
const text = () => flat(container.textContent)
/** The retry button inside the alert carrying `notice`, or null. */
const retryIn = notice => {
  const alert = [...container.querySelectorAll('div.wm-alert')]
    .find(el => (el.textContent || '').includes(notice))
  return alert ? [...alert.querySelectorAll('button')].find(b => (b.textContent || '').includes(T.I18N.en.econRetry) || (b.textContent || '').includes(T.I18N.zh.econRetry)) || null : null
}
const click = async button => {
  assert.ok(button, 'expected a retry button')
  await React.act(async () => { button.dispatchEvent(new window.MouseEvent('click', { bubbles: true })) })
  await flush()
}

// --- F154: navigation retention -------------------------------------------
test('costs revisit renders cached data with no new requests', async () => {
  setLocale('en')
  await boot('costs')
  assert.ok(text().includes('48.50'), 'billing figure loaded')
  calls.length = 0
  T.goLedgerTab('overview')
  await flush(8)
  T.goLedgerTab('costs')
  await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  assert.ok(text().includes('48.50'), 'cached billing figure paints on the first tick back')
  assert.equal(calls.length, 0, `no background refire on immediate revisit (got ${JSON.stringify(calls)})`)
  await flush(8)
  assert.ok(text().includes('48.50'), 'figure still shown after settling')
})

test('memberships revisit renders the cached list with no new requests', async () => {
  setLocale('en')
  await boot('memberships')
  assert.ok(text().includes('retention-acct'), 'membership list loaded')
  calls.length = 0
  T.goLedgerTab('costs')
  await flush(8)
  T.goLedgerTab('memberships')
  await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  assert.ok(text().includes('retention-acct'), 'cached list paints on the first tick back')
  assert.equal(calls.length, 0, `no background refire on immediate revisit (got ${JSON.stringify(calls)})`)
})

for (const locale of ['en', 'zh']) {
  test(`failed economics refresh keeps the comparison (${locale})`, async () => {
    setLocale(locale)
    const dict = T.I18N[locale]
    await boot('costs')
    assert.ok(text().includes('12.34'), 'economics comparison loaded')
    failing.add('/economics/summary')
    await React.act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['spend-sense', 'economics-summary'] })
    })
    await flush()
    assert.ok(text().includes('12.34'), 'last comparison retained after the failed refresh')
    assert.ok(text().includes(dict.econStale), 'one stale notice explains the retained figures')
    assert.ok(retryIn(dict.econStale), 'the stale notice carries a retry')
    assert.ok(!text().includes(TRANSPORT_BOOM), 'no raw transport exception in page content')
  })
}

test('economics retry recovers and clears the stale notice', async () => {
  setLocale('en')
  await boot('costs')
  failing.add('/economics/summary')
  await React.act(async () => {
    await queryClient.invalidateQueries({ queryKey: ['spend-sense', 'economics-summary'] })
  })
  await flush()
  assert.ok(text().includes(T.I18N.en.econStale), 'stale notice shown')
  failing.clear()
  econUsage = 56.78
  await click(retryIn(T.I18N.en.econStale))
  assert.ok(text().includes('56.78'), 'retry loads the fresh comparison')
  assert.ok(!text().includes(T.I18N.en.econStale), 'stale notice cleared after recovery')
})

// --- F153: concise page errors, neutral cards ------------------------------
for (const locale of ['en', 'zh']) {
  test(`failed billing read shows one concise alert and neutral cards (${locale})`, async () => {
    setLocale(locale)
    const dict = T.I18N[locale]
    await boot('costs', { fail: ['/billing/summary'] })
    assert.ok(text().includes(dict.costsSummaryReadFailure), 'one concise page-level failure')
    assert.ok(retryIn(dict.costsSummaryReadFailure), 'the alert carries a retry')
    assert.ok(!text().includes(TRANSPORT_BOOM), 'no raw transport exception in page content')
    assert.ok(!text().includes('hermes:api'), 'no IPC method name in page content')
    const repeats = text().split(dict.costsEvidenceUnavailable).length - 1
    assert.equal(repeats, 0, 'the failure is not repeated across every card')
    const dashes = [...container.querySelectorAll('.wm-cost-card-value')]
      .filter(el => (el.textContent || '').trim() === '—').length
    assert.ok(dashes >= 3, `failed cards stay neutral dashes (got ${dashes})`)
  })
}

test('failed billing refresh retains cached figures with a stale alert', async () => {
  setLocale('en')
  await boot('costs')
  assert.ok(text().includes('48.50'), 'billing figures loaded')
  failing.add('/billing/summary')
  await React.act(async () => {
    await queryClient.invalidateQueries({ queryKey: ['spend-sense', 'billing-summary'] })
  })
  await flush()
  assert.ok(text().includes('48.50'), 'cached figures retained after the failed refresh')
  assert.ok(text().includes(T.I18N.en.costsSummaryStale), 'one stale alert explains the retained figures')
  assert.ok(retryIn(T.I18N.en.costsSummaryStale), 'the stale alert carries a retry')
  failing.clear()
  await click(retryIn(T.I18N.en.costsSummaryStale))
  assert.ok(!text().includes(T.I18N.en.costsSummaryStale), 'stale alert cleared after recovery')
})

// --- identity change: keep the last read, refresh once --------------------
test('same backend reconnect shows the cache once the store is verified', async () => {
  setLocale('en')
  await boot('costs')
  assert.ok(text().includes('48.50'), 'billing figures loaded')
  calls.length = 0
  let releaseHealth
  let releaseBilling
  holds.set('/health', new Promise(resolve => { releaseHealth = resolve }))
  holds.set('/billing/summary', new Promise(resolve => { releaseBilling = resolve }))
  __bumpActivation()
  await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })
  assert.ok(!text().includes('48.50'), 'figures stay hidden while this activation is unverified')
  assert.equal($testConnectionId.get(), 'gateway-a', 'the connection id was reused')
  releaseHealth()
  await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })
  assert.ok(text().includes('48.50'), 'the same store shows the cached figures without waiting for billing')
  assert.ok(!text().includes('Connection changed'), 'a same-backend refresh is not shown as a failed read')
  releaseBilling()
  holds.clear()
  await flush()
  assert.ok(text().includes('48.50'), 'figures remain after the refresh settles')
  const costsPaths = ['/health', '/membership/fx', '/budgets/status', '/billing/summary',
    '/membership/accounts', '/rates', '/economics/summary?days=30&trend_months=6']
  for (const path of costsPaths) {
    const count = calls.filter(call => call === path).length
    assert.equal(count, 1, `${path} refires exactly once (got ${count})`)
  }
})

test('a reused connection id does not show the previous store', async () => {
  setLocale('en')
  await boot('costs')
  assert.ok(text().includes('48.50'), 'billing figures loaded')
  const original = respond
  let releaseBilling
  holds.set('/billing/summary', new Promise(resolve => { releaseBilling = resolve }))
  respond = path => path === '/health'
    ? { ok: true, contract: 4, version: 'test', db_present: true, store_id: STORE_B }
    : original(path)
  const usageKey = ['spend-sense', 'analytics', T.analyticsScope($testProfile.get(), $testGateway.get(), $testConnectionId.get()), 30, '', '', '', '', '', '']
  queryClient.setQueryData(usageKey, { ok: true, totals: { calls: 4 } })
  try {
    assert.equal($testConnectionId.get(), 'gateway-a')
    __bumpActivation()
    await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 30)) })
    assert.equal($testConnectionId.get(), 'gateway-a', 'the connection id did not change')
    assert.ok(!text().includes('48.50'), 'the other backend does not keep the previous figures')
    assert.equal(queryClient.getQueryState(usageKey)?.data, undefined, 'the other backend drops the usage report')
  } finally {
    releaseBilling()
    holds.clear()
    respond = original
  }
})

test('missing store id and a failed health check do not verify the previous store', async () => {
  setLocale('en')
  await boot('costs')
  assert.ok(text().includes('48.50'), 'billing figures loaded')
  const original = respond
  let releaseBilling
  holds.set('/billing/summary', new Promise(resolve => { releaseBilling = resolve }))
  respond = path => path === '/health'
    ? { ok: true, contract: 4, version: 'test', db_present: true }
    : original(path)
  try {
    __bumpActivation()
    await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })
    assert.ok(!text().includes('48.50'), 'a health payload without store_id does not reveal the cache')
    failing.add('/health')
    await React.act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['spend-sense', 'health'] })
    })
    await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })
    assert.ok(!text().includes('48.50'), 'a failed health check does not reveal the cache')
  } finally {
    releaseBilling()
    holds.clear()
    failing.delete('/health')
    respond = original
  }
})

test('a pending billing read restarts when the same profile returns', async () => {
  setLocale('en')
  let release
  const pending = new Promise(resolve => { release = resolve })
  try {
    await boot('costs', { pending: { path: '/billing/summary', promise: pending } })
    assert.ok(!text().includes('48.50'), 'the first billing read has not landed')
    await React.act(async () => { __bumpActivationQuiet(); $testProfile.set('other-profile') })
    await flush(2)
    hold = null
    const started = calls.filter(call => call === '/billing/summary').length
    await React.act(async () => { __bumpActivationQuiet(); $testProfile.set('default') })
    await flush()
    assert.ok(text().includes('48.50'), 'the returned profile loads its billing figures')
    assert.ok(!text().includes('Connection changed'), 'the abandoned read is not the page failure')
    assert.ok(calls.filter(call => call === '/billing/summary').length > started, 'the return starts a new billing read')
  } finally {
    release()
    $testProfile.set('default')
    hold = null
  }
})

test('a different profile does not keep the previous profile figures', async () => {
  setLocale('en')
  const { $testProfile } = lib
  await boot('costs')
  assert.ok(text().includes('48.50'), 'billing figures loaded')
  let release
  hold = { path: '/billing/summary', promise: new Promise(resolve => { release = resolve }) }
  await React.act(async () => { $testProfile.set('other-profile') })
  await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  assert.ok(!text().includes('48.50'), 'the other profile does not paint the previous profile figures')
  release()
  hold = null
  $testProfile.set('default')
  await flush()
})

test('a changed store id drops the cached read', async () => {
  setLocale('en')
  await boot('costs')
  assert.ok(text().includes('48.50'), 'billing figures loaded')
  let generation = 0
  const original = respond
  // The next health observation records the store. A later one that differs
  // drops the read that belonged to the first store.
  respond = path => {
    if (path === '/health') return { ok: true, contract: 4, version: 'test', db_present: true, store_id: generation ? 'b'.repeat(64) : 'a'.repeat(64) }
    return original(path)
  }
  try {
    await React.act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['spend-sense', 'health'] })
    })
    await flush()
    assert.ok(text().includes('48.50'), 'the first store observation keeps the loaded figures')
    const usageKey = ['spend-sense', 'analytics', T.analyticsScope($testProfile.get(), $testGateway.get(), $testConnectionId.get()), 30, '', '', '', '', '', '']
    queryClient.setQueryData(usageKey, { ok: true, totals: { calls: 4 } })
    generation = 1
    calls.length = 0
    await React.act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['spend-sense', 'health'] })
    })
    await flush()
    assert.ok(calls.some(call => call === '/billing/summary'), 'the new store refetches billing')
    assert.equal(queryClient.getQueryState(usageKey)?.data, undefined, 'the new store drops the usage report')
  } finally {
    respond = original
  }
})

test('returning to a visited profile reverifies its cache and ignores the other profile', async () => {
  setLocale('en')
  await boot('costs')
  assert.ok(text().includes('48.50'), 'profile A loaded')
  const usageKey = ['spend-sense', 'analytics', T.analyticsScope($testProfile.get(), $testGateway.get(), $testConnectionId.get()), 30, '', '', '', '', '', '']
  queryClient.setQueryData(usageKey, { ok: true, totals: { calls: 4 } })
  const original = respond
  let releaseHealth
  let releaseBilling
  try {
    billedUsd = 1.25
    respond = path => path === '/health'
      ? { ok: true, contract: 4, version: 'test', db_present: true, store_id: STORE_B }
      : original(path)
    await React.act(async () => { $testProfile.set('other-profile') })
    await flush()
    assert.ok(text().includes('1.25'), 'profile B loaded from its own health check')
    assert.ok(!text().includes('48.50'), 'profile B does not show profile A')

    billedUsd = 48.5
    respond = path => path === '/health'
      ? { ok: true, contract: 4, version: 'test', db_present: true, store_id: STORE_A }
      : original(path)
    holds.set('/health', new Promise(resolve => { releaseHealth = resolve }))
    holds.set('/billing/summary', new Promise(resolve => { releaseBilling = resolve }))
    await React.act(async () => { $testProfile.set('default') })
    await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 30)) })
    assert.ok(!text().includes('48.50'), 'cached A stays hidden while A health is delayed')
    assert.equal(queryClient.getQueryState(usageKey)?.data?.totals?.calls, 4, 'the usage cache is retained until the store is known')
    releaseHealth()
    await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 30)) })
    assert.ok(text().includes('48.50'), 'the same store shows the cached profile without waiting for billing')
    releaseBilling()
    holds.clear()
    await flush()

    await React.act(async () => { $testProfile.set('other-profile') })
    await flush()
    failing.add('/health')
    holds.set('/billing/summary', new Promise(resolve => { releaseBilling = resolve }))
    await React.act(async () => { $testProfile.set('default') })
    await flush()
    assert.ok(!text().includes('48.50'), 'a failed health check does not reveal the cached profile')
    failing.delete('/health')
    respond = path => path === '/health'
      ? { ok: true, contract: 4, version: 'test', db_present: true }
      : original(path)
    await React.act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['spend-sense', 'health'] })
    })
    await flush()
    assert.ok(!text().includes('48.50'), 'a health payload without store_id does not reveal the cached profile')
    respond = path => path === '/health'
      ? { ok: true, contract: 4, version: 'test', db_present: true, store_id: STORE_B }
      : original(path)
    await React.act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['spend-sense', 'health'] })
    })
    await flush()
    assert.ok(!text().includes('48.50'), 'a replaced store does not keep the cached profile')
    assert.equal(queryClient.getQueryState(usageKey)?.data, undefined, 'a replaced store drops the retained usage report')
  } finally {
    releaseHealth?.()
    releaseBilling?.()
    holds.clear()
    failing.delete('/health')
    $testProfile.set('default')
    respond = original
    billedUsd = 48.5
  }
})

test('returning to a visited connection reverifies a replaced store', async () => {
  setLocale('en')
  await boot('costs')
  assert.ok(text().includes('48.50'), 'connection A loaded')
  const usageKey = ['spend-sense', 'analytics', T.analyticsScope($testProfile.get(), $testGateway.get(), $testConnectionId.get()), 30, '', '', '', '', '', '']
  queryClient.setQueryData(usageKey, { ok: true, totals: { calls: 4 } })
  const original = respond
  let releaseBilling
  try {
    respond = path => path === '/health'
      ? { ok: true, contract: 4, version: 'test', db_present: true, store_id: STORE_B }
      : original(path)
    holds.set('/billing/summary', new Promise(resolve => { releaseBilling = resolve }))
    await React.act(async () => { $testConnectionId.set('gateway-b') })
    await flush()
    assert.ok(!text().includes('48.50'), 'connection B does not show connection A while its own read is pending')
    await React.act(async () => { $testConnectionId.set('gateway-a') })
    await flush()
    assert.ok(!text().includes('48.50'), 'a replaced store behind the same path stays hidden')
    assert.equal(queryClient.getQueryState(usageKey)?.data, undefined, 'the replaced connection drops the retained usage report')
  } finally {
    releaseBilling?.()
    holds.clear()
    $testConnectionId.set('gateway-a')
    respond = original
  }
})

test('a first store id does not verify a cache whose store was unknown', async () => {
  setLocale('en')
  const original = respond
  respond = path => path === '/health'
    ? { ok: true, contract: 4, version: 'test', db_present: true }
    : original(path)
  $testProfile.set('storeless')
  let releaseBilling
  try {
    await boot('costs')
    assert.ok(text().includes('48.50'), 'the profile loaded without a store id')
    const usageKey = ['spend-sense', 'analytics', T.analyticsScope($testProfile.get(), $testGateway.get(), $testConnectionId.get()), 30, '', '', '', '', '', '']
    queryClient.setQueryData(usageKey, { ok: true, totals: { calls: 7 } })
    billedUsd = 1.25
    respond = path => path === '/health'
      ? { ok: true, contract: 4, version: 'test', db_present: true, store_id: STORE_B }
      : original(path)
    await React.act(async () => { $testProfile.set('other-profile') })
    await flush()
    assert.ok(text().includes('1.25'), 'the other profile loaded after its own health check')
    assert.ok(!text().includes('48.50'), 'the other profile health check does not show the unknown cache')
    respond = path => path === '/health'
      ? { ok: true, contract: 4, version: 'test', db_present: true, store_id: STORE_A }
      : original(path)
    holds.set('/billing/summary', new Promise(resolve => { releaseBilling = resolve }))
    await React.act(async () => { $testProfile.set('storeless') })
    await flush()
    assert.ok(!text().includes('48.50'), 'the first store id does not reveal the unknown cache')
    assert.equal(queryClient.getQueryState(usageKey)?.data, undefined, 'the unknown usage report is dropped')
  } finally {
    releaseBilling?.()
    holds.clear()
    $testProfile.set('default')
    respond = original
  }
})

test('a fresh usage read shows while health does not confirm the store', async () => {
  setLocale('en')
  await boot('usage')
  assert.ok(text().includes('50'), 'the first usage report loaded')
  failing.add('/health')
  analyticsCalls = 77
  try {
    await React.act(async () => { __bumpActivation() })
    await flush()
    assert.ok(text().includes('77'), 'this activation’s usage report is shown')
    assert.ok(!text().includes('Reading timestamped calls'), 'a failed health check does not leave the fresh report loading')
  } finally {
    failing.delete('/health')
    analyticsCalls = 50
  }
})

// --- connection indicator: health vs retrieval ------------------------------
test('pill reads error while every request fails', async () => {
  setLocale('en')
  await boot('costs', { fail: ['all'] })
  assert.ok(text().includes(T.I18N.en.connStatus_error), 'pill reads error on transport-level outage')
})

test('isolated billing failure keeps the pill Live with a page alert', async () => {
  setLocale('en')
  const dict = T.I18N.en
  // Healthy transport, one failed retrieval: the pill reports connection
  // health (Live) while the page owns the failure with one concise alert.
  await boot('costs', { fail: ['/billing/summary'] })
  assert.ok(text().includes(dict.costsSummaryReadFailure), 'page alert owns the retrieval failure')
  assert.ok(text().includes(dict.connStatus_live), 'pill reports the healthy connection')
  // Recovery clears the alert and loads the figures.
  failing.clear()
  await click(retryIn(dict.costsSummaryReadFailure))
  assert.ok(text().includes('48.50'), 'figures load after retry')
  assert.ok(!text().includes(dict.costsSummaryReadFailure), 'alert cleared after recovery')
  assert.ok(text().includes(dict.connStatus_live), 'pill Live after recovery')
})

test('WP40 strings exist in English and Chinese', () => {
  for (const key of ['econStale', 'costsSummaryReadFailure', 'costsSummaryStale']) {
    for (const locale of ['en', 'zh']) {
      const value = T.I18N[locale]?.[key]
      assert.equal(typeof value, 'string', `${key} is a string in ${locale}`)
      assert.ok(value.length > 0, `${key} is non-empty in ${locale}`)
    }
  }
})

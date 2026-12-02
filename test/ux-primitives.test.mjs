// Run: node --test --test-force-exit test/*.test.mjs
// Phase A shared primitives (design/proposal.md §3–§4): token roles, product
// header, nine-tab navigation, opaque tooltips and async-button feedback.
// Real React + jsdom harness, same as sidebar/membership tests. No production
// page is rebuilt here; these tests pin the shared layer PR-B/C/D build on.
import assert from 'node:assert/strict'
import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { after, test } from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'

const ROOT = fileURLToPath(new URL('..', import.meta.url)).replace(/\/$/, '')
const HARNESS_MODULES = join(ROOT, 'test', 'harness', 'node_modules')
if (!existsSync(join(HARNESS_MODULES, '@tanstack', 'react-query'))) {
  throw new Error('real-query harness is not installed: run `npm ci --prefix test/harness`')
}
const work = mkdtempSync(join(tmpdir(), 'wm-ux-'))
process.on('exit', () => rmSync(work, { recursive: true, force: true }))
const entry = join(work, 'entry.mjs')
writeFileSync(entry, `
export { default as plugin, __test as T } from '${join(ROOT, 'desktop', 'plugin.js')}'
export * as React from 'react'
export * as ReactDOMClient from 'react-dom/client'
export { QueryClientProvider, queryClient, i18nBackend, host } from '@hermes/plugin-sdk'
`)
const bundle = join(work, 'bundle.mjs')
const esbuild = (await import(pathToFileURL(join(HARNESS_MODULES, 'esbuild', 'lib', 'main.js')).href)).default
await esbuild.build({
  entryPoints: [entry], bundle: true, format: 'esm', platform: 'node', outfile: bundle,
  alias: {
    '@hermes/plugin-sdk': join(ROOT, 'test', 'harness', 'real-sdk.mjs'),
    react: join(HARNESS_MODULES, 'react'),
    'react-dom': join(HARNESS_MODULES, 'react-dom'),
  },
  nodePaths: [HARNESS_MODULES], logLevel: 'warning',
})
const { JSDOM } = await import(pathToFileURL(join(HARNESS_MODULES, 'jsdom', 'lib', 'api.js')).href)
const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' })
const define = (name, value) => Object.defineProperty(globalThis, name, { value, configurable: true, writable: true })
define('window', dom.window); define('document', dom.window.document); define('navigator', dom.window.navigator)
define('HTMLElement', dom.window.HTMLElement); define('Node', dom.window.Node)
define('MouseEvent', dom.window.MouseEvent); define('KeyboardEvent', dom.window.KeyboardEvent); define('Event', dom.window.Event)
globalThis.IS_REACT_ACT_ENVIRONMENT = true
const lib = await import(pathToFileURL(bundle).href)
const { T, React, ReactDOMClient, QueryClientProvider, queryClient, i18nBackend, host } = lib
const enT = (key, ...args) => {
  const entry = T.I18N.en[key]
  return typeof entry === 'function' ? entry(...args) : entry ?? key
}
i18nBackend.t = enT
// Register with a benign transport so LedgerPage can mount its real pages.
lib.plugin.register({
  rest: async path => {
    if (path.startsWith('/membership/accounts')) return { ok: true, accounts: [], store: { loaded: true, error: '' }, notes: [] }
    if (path.startsWith('/membership/plans')) return { ok: true, plans: [], vocabulary: {} }
    if (path.startsWith('/economics')) return { ok: true, headline: {}, accounts: [] }
    if (path.startsWith('/allowance')) return { ok: true, accounts: [] }
    if (path.startsWith('/analytics')) return { ok: true, totals: {}, rows: [], buckets: [] }
    if (path.startsWith('/billing')) return { ok: true, billing: {}, profiles: [] }
    if (path.startsWith('/rates')) return { ok: true, catalogue: { source: 'test' } }
    return { ok: true, accounts: [], totals: {} }
  },
  storage: { get: (_k, d) => d, set() {}, delete() {} },
  register() {}, registerMany() {}, onDispose() {}, onEvent: () => () => {},
  setTimeout: fn => { const t = setTimeout(fn, 0); return () => clearTimeout(t) },
  setInterval: () => () => {},
  addEventListener: () => () => {},
  os: {}, pet: null, i18n: { register() {}, t: key => key },
})
const roots = []
after(async () => { for (const r of roots) await React.act(async () => r.unmount()) })
const renderEl = async element => {
  const container = document.createElement('div'); document.body.appendChild(container)
  const root = ReactDOMClient.createRoot(container); roots.push(root)
  await React.act(async () => root.render(React.createElement(QueryClientProvider, { client: queryClient }, element)))
  return container
}
const flush = async (times = 3) => {
  await React.act(async () => { for (let i = 0; i < times; i += 1) await new Promise(r => setTimeout(r, 0)) })
}
const pricingReport = ({unpricedTokens=20,unpricedCalls=1}={}) => ({
  ok: true,
  totals: { list_usd: 1.25, billed_usd: null, billed_complete: false, calls: 3, tokens: 100,
    input_tokens: 70, output_tokens: 30, cache_read_tokens: 0, cache_write_tokens: 0,
    unpriced_tokens: unpricedTokens, unpriced_calls: unpricedCalls, priced_tokens: 100-unpricedTokens,
    cache_hit_rate: null, billing_mix: { estimated: 3 }, economics: {} },
  pricing_coverage: { coverage: unpricedTokens ? .8 : 1 }, by_model: [], by_route: [], by_scope: [],
  trend: { buckets: [], granularity: 'day' },
  window: { since: '2026-10-18', until: '2026-11-16', since_local: '2026-10-18', until_local: '2026-11-16', timezone: 'UTC' },
  recording: { since: '2026-10-18', last: '2026-11-16' }, previous: { comparable: false, reason: 'no_previous_calls' },
  attribution: {}, options: { models: [], providers: [], surfaces: [], tasks: [], operations: [] },
})
// LedgerPage tests must own the whole document: earlier roots stay mounted
// until `after`, and the focus-restoration effect queries the document, so a
// leftover tab bar from another test would receive (or mask) the focus.
const resetDom = async () => {
  for (const root of roots.splice(0)) await React.act(async () => root.unmount())
  document.body.innerHTML = ''
}

test('SHARED_CSS names the Phase A roles and enforces [hidden]', () => {
  assert.match(T.SHARED_CSS, /--wm-surface:var\(--ui-fill-primary\)/)
  assert.match(T.SHARED_CSS, /--wm-surface-raised:var\(--ui-fill-secondary\)/)
  assert.match(T.SHARED_CSS, /--wm-border:var\(--ui-stroke-secondary\)/)
  assert.match(T.SHARED_CSS, /--wm-text:var\(--ui-text-primary\)/)
  assert.match(T.SHARED_CSS, /--wm-action:var\(--ui-accent\)/)
  assert.match(T.SHARED_CSS, /--wm-positive:/)
  assert.match(T.SHARED_CSS, /--wm-attention:var\(--ui-warning,var\(--wm-action\)\)/)
  assert.match(T.SHARED_CSS, /--wm-space-3:12px/)
  assert.match(T.SHARED_CSS, /--wm-font-display:25px/)
  assert.match(T.SHARED_CSS, /--wm-radius-card:10px/)
  assert.doesNotMatch(T.SHARED_CSS, /#[0-9a-f]{3,8}/i, 'semantic colours come from Hermes host tokens')
  // Finding: a hidden certainty chip must stay hidden despite display:inline-flex.
  assert.match(T.SHARED_CSS, /\[hidden\]\{display:none!important\}/)
  assert.match(T.SHARED_CSS, /\.wm-status-chip,.wm-certainty\{display:inline-flex/)
})

test('shared tooltip styles are opaque and reach both pane and product surfaces', () => {
  assert.match(T.SHARED_CSS, /\.wm-info\{position:relative/)
  assert.match(T.SHARED_CSS, /\.wm-info-btn\{[^}]*width:24px;height:24px/)
  assert.match(T.SHARED_CSS, /\.wm-info-btn::after\{[^}]*width:max\(9px,\.58em\);height:max\(9px,\.58em\)/)
  assert.match(T.SHARED_CSS, /\.wm-info-pop\{[^}]*background-color:Canvas[^}]*background-image:linear-gradient\(var\(--wm-surface-raised\)/)
  assert.match(T.PRODUCT_CSS, /\.wm-product-tabs\{[^}]*position:sticky[^}]*background-color:Canvas[^}]*background-image:linear-gradient\(var\(--wm-surface\)/)
  assert.match(T.METER_CSS, /wm-info-pop/, 'pane bundle carries the shared tooltip')
  assert.match(T.ANALYTICS_CSS, /wm-info-pop/, 'product bundle carries the shared tooltip')
})

test('layout breakpoints use container queries on the plugin root, not the viewport', () => {
  assert.match(T.ANALYTICS_CSS, /container-type:inline-size/)
  assert.match(T.PRODUCT_CSS, /@container\(max-width:620px\)/)
  assert.match(T.PRODUCT_CSS, /@container\(max-width:760px\)/)
  // The header row itself never wraps: the brand and destinations wrap inside
  // their own group so the connection indicator cannot be pushed to a second
  // row on a healthy, narrow pane.
  assert.match(T.PRODUCT_CSS, /\.wm-product-tabs\{[^}]*flex-wrap:nowrap[^}]*overflow:visible/)
  assert.match(T.PRODUCT_CSS, /\.wm-product-tabs-main\{[^}]*flex-wrap:wrap[^}]*min-width:0/)
})

test('LedgerTabs: nine tabs in order, roving tabindex, click and arrow navigation', async () => {
  T.$ledgerTab.set('overview')
  const container = await renderEl(React.createElement(T.LedgerTabs))
  const tabs = [...container.querySelectorAll('[role="tab"]')]
  assert.deepEqual(tabs.map(el => el.getAttribute('aria-label')), ['Overview', 'Usage', 'Costs', 'Projects', 'Memberships', 'Reports', 'Model News', 'Settings', 'About & Support'])
  assert.ok(tabs.every(el => !el.querySelector('.wm-product-tab-number')),
    'section numbers belong in Usage, not on the top-level navigation tabs')
  assert.equal(tabs[0].getAttribute('aria-selected'), 'true')
  assert.deepEqual(tabs.map(el => el.tabIndex), [0, -1, -1, -1, -1, -1, -1, -1, -1], 'only the active tab is tabbable')

  await React.act(async () => tabs[2].click()); await flush()
  assert.equal(T.$ledgerTab.get(), 'costs')
  const after = [...container.querySelectorAll('[role="tab"]')]
  assert.equal(after[2].getAttribute('aria-selected'), 'true')
  assert.deepEqual(after.map(el => el.tabIndex), [-1, -1, 0, -1, -1, -1, -1, -1, -1])

  // ArrowRight from Costs moves selection and focus to Projects.
  await React.act(async () => {
    after[2].dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true }))
  }); await flush()
  assert.equal(T.$ledgerTab.get(), 'projects')
  assert.equal(document.activeElement.getAttribute('aria-label'), 'Projects')

  // End / Home bound the list.
  const current = [...container.querySelectorAll('[role="tab"]')]
  await React.act(async () => {
    current[3].dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'End', bubbles: true, cancelable: true }))
  }); await flush()
  assert.equal(T.$ledgerTab.get(), 'about')
  const last = [...container.querySelectorAll('[role="tab"]')]
  await React.act(async () => {
    last[8].dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Home', bubbles: true, cancelable: true }))
  }); await flush()
  assert.equal(T.$ledgerTab.get(), 'overview')
})

test('LedgerTabs: Chinese labels render through the dictionary', async () => {
  i18nBackend.t = (key, ...args) => {
    const entry = T.I18N.zh[key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  try {
    T.$ledgerTab.set('overview')
    const container = await renderEl(React.createElement(T.LedgerTabs))
    const tabs = [...container.querySelectorAll('[role="tab"]')]
    assert.deepEqual(tabs.map(el => el.getAttribute('aria-label')),
      ['总览', '用量', '费用', '项目', '会员', '报告', '模型动态', '设置', '关于与支持'])
  } finally {
    i18nBackend.t = enT
  }
})

test('ProductHeader renders one h1, subtitle and actions in the shared heading', async () => {
  const container = await renderEl(React.createElement(T.ProductHeader, {
    title: 'Overview', subtitle: 'One line.',
    actions: React.createElement('button', { type: 'button' }, 'Act'),
  }))
  const header = container.querySelector('header.wm-product-heading')
  assert.ok(header)
  assert.equal(header.querySelector('h1').textContent, 'Overview')
  assert.equal(header.querySelector('p').textContent, 'One line.')
  assert.equal(header.querySelector('button').textContent, 'Act')
  const bare = await renderEl(React.createElement(T.ProductHeader, { title: 'Costs' }))
  assert.equal(bare.querySelector('p'), null, 'subtitle is optional')
})

test('ProductShell shares themed chrome and keeps the nine-tab bar outside page content', async () => {
  T.$ledgerTab.set('memberships')
  const container = await renderEl(React.createElement(T.ProductShell, {
    pageStyles: '.wp01-test{display:block}',
    children: React.createElement('main', { children: 'Page content' }),
  }))
  const shell = container.querySelector('.wm-analytics.wm-product')
  assert.ok(shell)
  assert.equal(shell.querySelector('style').textContent.includes('.wp01-test'), true)
  assert.equal(shell.querySelectorAll('.wm-product-tabs [role="tab"]').length, 9)
  assert.equal(shell.querySelector('.wm-product-tabs').nextElementSibling.tagName, 'MAIN')
  assert.equal(shell.querySelector('main').textContent, 'Page content')
})

test('ProductCard and StatusChip expose reusable semantic variants', async () => {
  const card = await renderEl(React.createElement(T.ProductCard, {
    as: 'article', className: 'wm-product-section', 'aria-label': 'Evidence',
    children: 'Content',
  }))
  const article = card.querySelector('article.wm-product-card.wm-product-section')
  assert.equal(article.getAttribute('aria-label'), 'Evidence')
  assert.equal(article.textContent, 'Content')

  const chip = await renderEl(React.createElement(T.StatusChip, {
    tone: 'attention', children: 'Unreported',
  }))
  assert.equal(chip.querySelector('.wm-status-chip').getAttribute('data-tone'), 'attention')
  assert.equal(chip.querySelector('.wm-status-chip').textContent, 'Unreported')
})

test('AsyncButton: pending blocks duplicate clicks; success/error announce beside it', async () => {
  let clicks = 0
  const pending = await renderEl(React.createElement(T.AsyncButton, {
    status: 'pending', pendingLabel: 'Saving…', onClick: () => { clicks += 1 }, children: 'Save',
  }))
  const btn = pending.querySelector('button')
  assert.equal(btn.disabled, true)
  assert.equal(btn.getAttribute('aria-busy'), 'true')
  assert.equal(btn.textContent, 'Saving…')
  await React.act(async () => btn.click())
  assert.equal(clicks, 0, 'a disabled pending button cannot be clicked again')

  const ok = await renderEl(React.createElement(T.AsyncButton, {
    status: 'success', successLabel: 'Saved.', onClick: () => { clicks += 1 }, children: 'Save',
  }))
  assert.equal(ok.querySelector('button').disabled, false)
  assert.equal(ok.querySelector('.wm-async-status').getAttribute('role'), 'status')
  assert.equal(ok.querySelector('.wm-async-status').textContent, 'Saved.')

  const bad = await renderEl(React.createElement(T.AsyncButton, {
    status: 'error', errorLabel: 'Not saved.', children: 'Save',
  }))
  assert.equal(bad.querySelector('.wm-async-status').getAttribute('role'), 'alert')
})

test('InfoTip: focus opens an accessible tooltip, Escape closes it', async () => {
  T.$infoOpen.set(null)
  const container = await renderEl(React.createElement(T.InfoTip, {
    id: 'ux-test', label: 'About this figure', text: 'Priced when recorded.',
  }))
  const btn = container.querySelector('.wm-info-btn')
  assert.equal(btn.getAttribute('aria-expanded'), 'false')
  await React.act(async () => btn.focus()); await flush()
  const pop = container.querySelector('.wm-info-pop')
  assert.ok(pop, 'focus opens the tooltip')
  assert.equal(pop.getAttribute('role'), 'tooltip')
  assert.equal(pop.textContent, 'Priced when recorded.')
  assert.equal(btn.getAttribute('aria-expanded'), 'true')
  assert.equal(btn.getAttribute('aria-describedby'), 'wm-info-ux-test')
  await React.act(async () => {
    btn.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
  }); await flush()
  assert.equal(container.querySelector('.wm-info-pop'), null, 'Escape closes the tooltip')
  assert.equal(document.activeElement, btn, 'Escape leaves focus on the help control')
  T.$infoOpen.set(null)
})

test('InfoTip: unmounting its owner clears stale open state', async () => {
  T.$infoOpen.set(null)
  const container = await renderEl(React.createElement(T.InfoTip, {
    id: 'ux-unmount', label: 'About this figure', text: 'Priced when recorded.',
  }))
  const btn = container.querySelector('.wm-info-btn')
  await React.act(async () => btn.focus()); await flush()
  assert.equal(T.$infoOpen.get(), 'ux-unmount')
  const root = roots.pop()
  await React.act(async () => root.unmount())
  assert.equal(T.$infoOpen.get(), null, 'unmount cleanup clears this tooltip without leaving page-level state behind')
})

test('LedgerPage: keyboard navigation restores focus to the newly mounted selected tab', async () => {
  // Regression: LedgerPage replaces the whole page (tab bar included) on a
  // tab change. Focusing the outgoing tab lost focus to <body>, so a second
  // arrow key went nowhere. This renders the real LedgerPage, not LedgerTabs
  // in isolation.
  await resetDom()
  T.$ledgerTab.set('overview')
  const container = await renderEl(React.createElement(T.LedgerPage))
  await flush(4)
  const firstBar = container.querySelector('.wm-product-tabs')
  assert.ok(firstBar, 'the ledger page mounts a tab bar')
  const overviewTab = [...container.querySelectorAll('[role="tab"]')]
    .find(el => el.getAttribute('aria-label') === 'Overview')
  const periodInfo = container.querySelector('.wm-info-btn[aria-controls="wm-info-overview-periods"]')
  assert.ok(periodInfo, 'the usage scope has an accessible explanation control')
  await React.act(async () => periodInfo.focus()); await flush(2)
  assert.equal(T.$infoOpen.get(), 'overview-periods', 'focusing the info control opens its tooltip')
  await React.act(async () => {
    overviewTab.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true }))
  }); await flush(4)
  assert.equal(T.$ledgerTab.get(), 'usage')
  assert.equal(T.$infoOpen.get(), null, 'tab navigation dismisses a tooltip from the old page')
  assert.notEqual(container.querySelector('.wm-product-tabs'), firstBar,
    'the page (and its tab bar) was actually replaced')
  assert.equal(document.activeElement?.getAttribute('aria-label'), 'Usage',
    'focus is restored to the newly mounted selected tab')
  assert.equal(document.activeElement?.getAttribute('aria-selected'), 'true')

  // A second arrow continues from the restored focus without re-tabbing.
  await React.act(async () => {
    document.activeElement.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true }))
  }); await flush(4)
  assert.equal(T.$ledgerTab.get(), 'costs')
  assert.equal(document.activeElement?.getAttribute('aria-label'), 'Costs')

  // Mouse navigation does not get focus forced by the keyboard path.
  T.$ledgerTab.set('overview'); await flush(4)
  const costsTab = [...container.querySelectorAll('[role="tab"]')]
    .find(el => el.getAttribute('aria-label') === 'Costs')
  await React.act(async () => costsTab.click()); await flush(4)
  assert.equal(T.$ledgerTab.get(), 'costs')
  assert.notEqual(document.activeElement?.getAttribute('aria-label'), 'Memberships')
})

test('LedgerPage: a no-op Home/End press does not leak focus restoration into mouse navigation', async () => {
  // Edge case: Home on Overview (or End on About & Support) selects the tab
  // that is already active, so no page transition mounts a new tab bar to
  // consume the keyboard flag. A later mouse navigation must not be
  // force-focused.
  await resetDom()
  T.$ledgerTab.set('overview')
  const container = await renderEl(React.createElement(T.LedgerPage))
  await flush(4)
  const overviewTab = [...container.querySelectorAll('[role="tab"]')]
    .find(el => el.getAttribute('aria-label') === 'Overview')
  await React.act(async () => {
    overviewTab.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Home', bubbles: true, cancelable: true }))
  }); await flush(4)
  assert.equal(T.$ledgerTab.get(), 'overview', 'Home on the first tab is a no-op')

  const costsTab = [...container.querySelectorAll('[role="tab"]')]
    .find(el => el.getAttribute('aria-label') === 'Costs')
  await React.act(async () => costsTab.click()); await flush(4)
  assert.equal(T.$ledgerTab.get(), 'costs')
  const costsNow = [...container.querySelectorAll('[role="tab"]')].find(el => el.getAttribute('aria-label') === 'Costs')
  assert.notEqual(document.activeElement, costsNow,
    'mouse navigation after a no-op key press must not receive restored focus')

  // Same at the other end: End on About & Support is a no-op.
  T.$ledgerTab.set('about'); await flush(4)
  const aboutTab = [...container.querySelectorAll('[role="tab"]')]
    .find(el => el.getAttribute('aria-label') === 'About & Support')
  await React.act(async () => {
    aboutTab.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'End', bubbles: true, cancelable: true }))
  }); await flush(4)
  assert.equal(T.$ledgerTab.get(), 'about', 'End on the last tab is a no-op')
  const overviewTab2 = [...container.querySelectorAll('[role="tab"]')]
    .find(el => el.getAttribute('aria-label') === 'Overview')
  await React.act(async () => overviewTab2.click()); await flush(4)
  assert.equal(T.$ledgerTab.get(), 'overview')
  const overviewNow = [...container.querySelectorAll('[role="tab"]')]
    .find(el => el.getAttribute('aria-label') === 'Overview')
  assert.notEqual(document.activeElement, overviewNow,
    'mouse navigation after a no-op End must not receive restored focus')
})

test('Overview pricing action opens unfiltered 30-day Usage coverage and focuses its evidence', async () => {
  await resetDom()
  queryClient.clear()
  const previousRest = T.getRest()
  const requests = []
  const response = pricingReport()
  T.setRest(async path => {
    requests.push(path)
    if (path.startsWith('/analytics?days=')) return response
    return previousRest(path)
  })
  try {
    const scope = T.analyticsScope(host.state.profile.get(), host.state.gateway.get(),
      host.state.connectionId.get())
    T.$analytics.set({ [scope]: {
      ...T.analyticsInitialState(), days: 7,
      filters: { model: 'old-model', provider: 'old-provider', surface: 'old-surface', task: 'old-task', parent: 'old-parent', scope: 'direct' },
    } })
    T.$ledgerTab.set('overview')
    const container = await renderEl(React.createElement(T.LedgerPage))
    await flush(8)
    const action = [...container.querySelectorAll('.wm-attention-rows button')]
      .find(button => button.textContent.trim() === enT('ovPricingAction'))
    assert.ok(action, 'Overview presents the specific pricing coverage action')
    assert.equal(action.type, 'button', 'the action uses native keyboard-operable button semantics')
    assert.equal(action.tabIndex, 0)
    await React.act(async () => action.focus())
    assert.equal(document.activeElement, action, 'the action can receive keyboard focus')
    await React.act(async () => action.click())
    await flush(8)

    assert.equal(T.$ledgerTab.get(), 'usage', 'activation opens Usage')
    assert.ok(requests.includes('/analytics?days=30'), 'the issue is queried for the last 30 days')
    const state = T.$analytics.get()[scope]
    assert.equal(state.days, 30)
    assert.deepEqual(state.filters, { model: '', provider: '', surface: '', task: '', parent: '', scope: '' },
      'existing filters cannot hide the pricing issue')
    const target = container.querySelector('#wm-usage-pricing-coverage')
    assert.ok(target, 'Usage exposes the specific coverage evidence')
    assert.equal(target.getAttribute('aria-label'), enT('usagePricingCoverageLabel', 30))
    assert.equal(target.tabIndex, -1)
    assert.equal(document.activeElement, target, 'focus moves to the pricing evidence for keyboard users')
    assert.equal(T.$analyticsFocus.get(), null, 'the one-shot focus request is consumed')

    const zhT = (key, ...args) => {
      const entry = T.I18N.zh[key]
      return typeof entry === 'function' ? entry(...args) : entry ?? key
    }
    const period = container.querySelector(`select[aria-label="${enT('usageFilterPeriodTip')}"]`)
    assert.ok(period, 'Usage exposes the reporting period control')
    i18nBackend.t = zhT
    await React.act(async () => {
      period.value = '90'
      period.dispatchEvent(new dom.window.Event('change', { bubbles: true }))
    })
    await flush(8)
    assert.equal(container.querySelector('#wm-usage-pricing-coverage').getAttribute('aria-label'),
      zhT('usagePricingCoverageLabel', 90), 'the accessible name follows the selected period and locale')
  } finally {
    i18nBackend.t = enT
    T.restoreRest(previousRest)
    queryClient.clear()
  }
})

test('cached Usage data does not consume the pending pricing focus before refresh completes', async () => {
  await resetDom()
  queryClient.clear()
  const previousRest = T.getRest()
  let analyticsFetches = 0
  let resolveFresh
  let freshResolved = false
  const freshReport = new Promise(resolve => { resolveFresh = value => { freshResolved = true; resolve(value) } })
  const scope = T.analyticsScope(host.state.profile.get(), host.state.gateway.get(),
      host.state.connectionId.get())
  const clearedFilters = T.analyticsInitialState().filters
  queryClient.setQueryData(T.analyticsQuery(30, clearedFilters, scope).queryKey,
    pricingReport({ unpricedTokens: 0, unpricedCalls: 0 }), { updatedAt: 0 })
  T.setRest(async path => {
    if (path.startsWith('/analytics?days=30')) {
      analyticsFetches += 1
      return analyticsFetches === 1 ? pricingReport() : freshReport
    }
    return previousRest(path)
  })
  try {
    T.$analytics.set({ [scope]: {
      ...T.analyticsInitialState(), days: 7,
      filters: { model: 'old-model', provider: 'old-provider', surface: '', task: '', parent: '', scope: '' },
    } })
    T.$analyticsFocus.set(null)
    T.$ledgerTab.set('overview')
    dom.window.history.replaceState(null, '', '#overview')
    const container = await renderEl(React.createElement(T.LedgerPage))
    await flush(8)
    const action = [...container.querySelectorAll('.wm-attention-rows button')]
      .find(button => button.textContent.trim() === enT('ovPricingAction'))
    assert.ok(action, 'Overview presents the pricing coverage action')
    await React.act(async () => action.click())
    await flush(8)

    assert.ok(analyticsFetches >= 2, 'the stale cached query starts its refresh after Overview loads')
    assert.equal(T.$analyticsFocus.get()?.target, 'pricing-coverage',
      'the one-shot focus remains pending while the cached report is being refreshed')
    const staleSummary = container.querySelector('.wm-usage-summary')
    assert.ok(staleSummary, 'the cached report keeps its primary figures while its refresh is pending')
    assert.equal(staleSummary.querySelectorAll('.wm-kpi').length, 4,
      'the cached summary stays limited to its four primary figures')
    assert.notEqual(document.activeElement, staleSummary,
      'the stale figures do not steal focus from the incoming pricing evidence')

    await React.act(async () => resolveFresh(pricingReport()))
    await flush(8)
    const evidence = container.querySelector('#wm-usage-pricing-coverage')
    assert.ok(evidence, 'the fresh report contains pricing evidence')
    assert.equal(document.activeElement, evidence, 'focus moves after the fresh report arrives')
    assert.equal(T.$analyticsFocus.get(), null, 'the focus request is consumed after the fresh report')
  } finally {
    if (!freshResolved) await React.act(async () => resolveFresh(pricingReport()))
    T.restoreRest(previousRest)
    queryClient.clear()
  }
})

test('hash navigation away from Usage clears pending pricing focus', async () => {
  await resetDom()
  const previousLocation = Object.getOwnPropertyDescriptor(globalThis, 'location')
  Object.defineProperty(globalThis, 'location', { value: dom.window.location, configurable: true, writable: true })
  try {
    await React.act(async () => {
      T.$analyticsFocus.set({ scope: 'test-scope', target: 'pricing-coverage' })
      T.$ledgerTab.set('usage')
      dom.window.history.replaceState(null, '', '#usage')
    })
    await renderEl(React.createElement(T.LedgerTabs))
    await flush(2)

    await React.act(async () => {
      dom.window.history.replaceState(null, '', '#settings')
      dom.window.dispatchEvent(new dom.window.HashChangeEvent('hashchange'))
    })
    await flush(2)
    assert.equal(T.$ledgerTab.get(), 'settings', 'hash navigation changes the selected tab')
    assert.equal(T.$analyticsFocus.get(), null, 'leaving Usage clears the abandoned focus request')

    await React.act(async () => {
      dom.window.history.replaceState(null, '', '#usage')
      dom.window.dispatchEvent(new dom.window.HashChangeEvent('hashchange'))
    })
    await flush(2)
    assert.equal(T.$ledgerTab.get(), 'usage')
    assert.equal(T.$analyticsFocus.get(), null, 'a later Usage visit does not reuse the stale request')
  } finally {
    if (previousLocation) Object.defineProperty(globalThis, 'location', previousLocation)
    else delete globalThis.location
  }
})

test('hash navigation honours the legacy settings-about link and ignores unknown host hashes', async () => {
  await resetDom()
  const previousLocation = Object.getOwnPropertyDescriptor(globalThis, 'location')
  Object.defineProperty(globalThis, 'location', { value: dom.window.location, configurable: true, writable: true })
  try {
    T.$ledgerTab.set('overview')
    dom.window.history.replaceState(null, '', '#overview')
    await renderEl(React.createElement(T.LedgerTabs))
    await flush(2)

    await React.act(async () => {
      dom.window.history.replaceState(null, '', '#settings-about')
      dom.window.dispatchEvent(new dom.window.HashChangeEvent('hashchange'))
    })
    await flush(2)
    assert.equal(T.$ledgerTab.get(), 'about', 'the legacy About deep link selects the About tab')

    await React.act(async () => {
      dom.window.history.replaceState(null, '', '#/settings?tab=a')
      dom.window.dispatchEvent(new dom.window.HashChangeEvent('hashchange'))
    })
    await flush(2)
    assert.equal(T.$ledgerTab.get(), 'about', 'an unknown host hash leaves the tab alone')
  } finally {
    if (previousLocation) Object.defineProperty(globalThis, 'location', previousLocation)
    else delete globalThis.location
  }
})

test('CopyableDiagnostic reports copies, resets on value change and ignores stale results', async () => {
  await resetDom()
  // Deterministic clipboard: the desktop bridge is the only route, so every
  // outcome below is driven, never host-dependent.
  const previousClipboard = Object.getOwnPropertyDescriptor(dom.window.navigator, 'clipboard')
  Object.defineProperty(dom.window.navigator, 'clipboard', { value: undefined, configurable: true })
  try {
    const container = document.createElement('div'); document.body.appendChild(container)
    const root = ReactDOMClient.createRoot(container); roots.push(root)
    const show = value => React.act(async () => {
      root.render(React.createElement(QueryClientProvider, { client: queryClient },
        React.createElement(T.CopyableDiagnostic, { label: 'Revision', value, copyable: true, t: enT })))
    })
    await show('rev-one'); await flush(2)
    assert.equal(container.querySelector('.wm-diagnostic-value').textContent, 'rev-one')
    await React.act(async () => { container.querySelector('button').click() }); await flush(2)
    assert.equal(container.querySelector('.wm-diagnostic-copy')?.textContent, 'Copy failed.')

    await show('rev-two'); await flush(2)
    assert.equal(container.querySelector('.wm-diagnostic-value').textContent, 'rev-two')
    assert.equal(container.querySelector('.wm-diagnostic-copy'), null, 'a new value clears the old feedback')

    let release
    window.hermesDesktop = { writeClipboard: () => new Promise(res => { release = res }) }
    await React.act(async () => { container.querySelector('button').click() })
    await show('rev-three'); await flush(2)
    await React.act(async () => { release() }); await flush(2)
    assert.equal(container.querySelector('.wm-diagnostic-copy'), null, 'a stale success never lands')
    delete window.hermesDesktop
  } finally {
    if (previousClipboard) Object.defineProperty(dom.window.navigator, 'clipboard', previousClipboard)
    else delete dom.window.navigator.clipboard
  }
})

test('narrow containers densify the tab strip for nine tabs', () => {
  assert.ok(T.PRODUCT_CSS.includes('.wm-product .wm-product-tab{padding:0 7px;font-size:12px;min-height:32px}'),
    'narrow tabs stay compact so eight fit the rows seven used')
})

test('every attention (attn*) string exists in both en and zh, and zh renders', () => {
  const enKeys = Object.keys(T.I18N.en).filter(k => k.startsWith('attn'))
  assert.ok(enKeys.length > 5, 'the attention copy set is non-trivial')
  for (const key of enKeys) {
    assert.ok(key in T.I18N.zh, `zh is missing attention key ${key}`)
    assert.equal(typeof T.I18N.zh[key], typeof T.I18N.en[key], `zh type matches en for ${key}`)
  }
  const zhT = (key, ...args) => {
    const entry = T.I18N.zh[key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  const items = T.needsAttention([{
    id: 'x', label: 'xAI', plan_id: null, effective_arrangement: 'unconfirmed', quota: { windows: [] },
  }], null, zhT)
  assert.equal(items.length, 1)
  assert.match(items[0].text, /未确认/, 'the zh attention message renders through the translator')

  const relationship = T.needsAttention([{
    id: 'shared', label: 'Shared route', effective_arrangement: 'invalid',
    route_relationship_status: 'stale', quota: { windows: [] },
  }], null, zhT)
  assert.equal(relationship[0].issue, 'relationship')
  assert.equal(T.attentionActionLabel(relationship[0].issue, enT), 'Confirm arrangement')
  assert.equal(T.attentionActionLabel(relationship[0].issue, zhT), '确认账单安排')
})

test('every Memberships layout (mem*) string exists in both en and zh', () => {
  const enKeys = Object.keys(T.I18N.en).filter(k => k.startsWith('mem'))
  assert.ok(enKeys.length > 10, 'the Memberships copy set is non-trivial')
  for (const key of enKeys) {
    assert.ok(key in T.I18N.zh, `zh is missing Memberships key ${key}`)
    assert.equal(typeof T.I18N.zh[key], typeof T.I18N.en[key], `zh type matches en for ${key}`)
  }
  const zhT = (key, ...args) => {
    const entry = T.I18N.zh[key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  assert.equal(T.arrangementLabel('subscription', zhT), '订阅')
  assert.equal(T.arrangementLabel('prepaid', zhT), '预付额度')
  assert.equal(T.arrangementLabel('api_only', zhT), '按量 API')
  assert.equal(T.arrangementLabel('unconfirmed', zhT), '未确认')
})

test('every Overview (ov*) string exists in both en and zh', () => {
  const enKeys = Object.keys(T.I18N.en).filter(k => k.startsWith('ov'))
  assert.ok(enKeys.length > 10, 'the Overview copy set is non-trivial')
  for (const key of enKeys) {
    assert.ok(key in T.I18N.zh, `zh is missing Overview key ${key}`)
    assert.equal(typeof T.I18N.zh[key], typeof T.I18N.en[key], `zh type matches en for ${key}`)
  }
})

test('Overview keeps four equal financial cards and adapts panels to compact panes', () => {
  assert.match(T.PRODUCT_CSS, /\.wm-overview-grid\{grid-template-columns:repeat\(2,minmax\(0,1fr\)\);grid-auto-rows:1fr;align-items:stretch\}/)
  assert.match(T.PRODUCT_CSS, /\.wm-usage-grid\{grid-template-columns:repeat\(2,minmax\(0,1fr\)\);grid-auto-rows:1fr;align-items:stretch\}/,
    'Usage shares the Overview 2x2 grid at normal widths')
  assert.doesNotMatch(T.PRODUCT_CSS, /@container\(min-width:1020px\).*wm-overview-grid/)
  assert.match(T.PRODUCT_CSS, /@container\(max-width:340px\)\{\.wm-product \.wm-overview-grid,\.wm-product \.wm-usage-grid\{grid-template-columns:1fr\}\}/,
    'only truly narrow panes stack the Overview and Usage cards')
  assert.match(T.PRODUCT_CSS, /\.wm-overview-grid \.wm-kpi,.wm-product \.wm-usage-grid \.wm-kpi\{display:grid;align-content:start;gap:7px;min-height:156px/,
    'Usage KPI cards share the Overview card anatomy')
  assert.match(T.PRODUCT_CSS, /border-left:3px solid var\(--wm-kpi-accent,var\(--ui-accent\)\)/,
    'Overview financial cards follow the accepted Costs accent rail treatment')
  assert.match(T.PRODUCT_CSS,
    /\.wm-product \.wm-product-summary\{display:grid;grid-template-columns:repeat\(auto-fit,minmax\(185px,1fr\)\)/,
    'the shared summary grid used by Costs and others is unchanged')
  assert.match(T.PRODUCT_CSS, /@container\(max-width:760px\)\{[^}]*\.wm-overview-panels\{grid-template-columns:1fr\}/,
    'narrow panes stack attention and model panels')
  assert.match(T.PRODUCT_CSS, /\.wm-kpi-figure\{[^}]*overflow-wrap:anywhere/,
    'long currency and fee values wrap inside the fixed columns')
  assert.match(T.PRODUCT_CSS, /\.wm-overview-model-fill\{[^}]*background:var\(--wm-action\)/,
    'model call bars use the host action token')
  assert.match(T.PRODUCT_CSS, /\.wm-overview-model-name strong\{[^}]*overflow-wrap:anywhere/,
    'long model names wrap inside the panel')
})

test('the methodology disclosure has a visible chevron for both states', () => {
  assert.match(T.PRODUCT_CSS, /\.wm-method summary::before\{content:"›"/)
  assert.match(T.PRODUCT_CSS, /\.wm-method\[open\] > summary::before\{transform:rotate\(90deg\)\}/)
  assert.match(T.PRODUCT_CSS, /summary::-[a-z]+-details-marker\{display:none\}/)
})

test('infoTipPlacement keeps the preferred alignment when it fits', () => {
  const R = (l, t, w, h) => ({ left: l, top: t, right: l + w, bottom: t + h, width: w, height: h })
  const scope = R(0, 0, 900, 700)
  const anchor = R(100, 100, 24, 24)
  const pop = R(100, 130, 260, 120)
  assert.deepEqual(T.infoTipPlacement(anchor, pop, scope, {}),
    { x: 'left', y: 'down', left: null, top: null })
  const corner = R(600, 300, 24, 24)
  assert.deepEqual(T.infoTipPlacement(corner, R(364, 174, 260, 120), scope, { dir: 'up', wide: true }),
    { x: 'right', y: 'up', left: null, top: null })
})

test('infoTipPlacement flips onto fitting edges near scope edges', () => {
  const R = (l, t, w, h) => ({ left: l, top: t, right: l + w, bottom: t + h, width: w, height: h })
  const scope = R(0, 0, 900, 700)
  // Right edge: left-aligned would run past the scope, right-aligned fits.
  assert.deepEqual(
    T.infoTipPlacement(R(700, 100, 24, 24), R(700, 130, 260, 120), scope, {}),
    { x: 'right', y: 'down', left: null, top: null })
  // Bottom edge: down would run past the scope, up fits.
  assert.deepEqual(
    T.infoTipPlacement(R(100, 620, 24, 24), R(100, 650, 260, 120), scope, {}),
    { x: 'left', y: 'up', left: null, top: null })
  // Left edge with a wide tip: right-aligned would run past the left edge.
  assert.deepEqual(
    T.infoTipPlacement(R(20, 100, 24, 24), R(-216, 130, 260, 120), scope, { wide: true }),
    { x: 'left', y: 'down', left: null, top: null })
  // Top edge with dir=up: up would run past the top, down fits.
  assert.deepEqual(
    T.infoTipPlacement(R(100, 20, 24, 24), R(100, -106, 260, 120), scope, { dir: 'up' }),
    { x: 'left', y: 'down', left: null, top: null })
})

test('infoTipPlacement clamps mid-container triggers in narrow scopes', () => {
  const R = (l, t, w, h) => ({ left: l, top: t, right: l + w, bottom: t + h, width: w, height: h })
  // A 260px popover from a mid-row trigger in a 300px scope fits neither pure
  // alignment: clamp its left edge to scope.right - width, relative to the anchor.
  const clamped = T.infoTipPlacement(R(177, 100, 24, 24), R(177, 130, 260, 160), R(10, 0, 300, 440), {})
  assert.equal(clamped.x, 'left')
  assert.equal(clamped.y, 'down')
  assert.equal(clamped.left, 50 - 177)
  assert.equal(clamped.top, null)
  // A tall popover with room neither below nor above clamps vertically.
  const tall = T.infoTipPlacement(R(100, 200, 24, 24), R(100, 230, 200, 300), R(0, 0, 900, 400), {})
  assert.equal(tall.y, 'down')
  assert.equal(tall.top, 100 - 200)
  assert.equal(tall.left, null)
})

test('infoTipPlacement keeps the preference without layout or without a fit', () => {
  const R = (l, t, w, h) => ({ left: l, top: t, right: l + w, bottom: t + h, width: w, height: h })
  const zero = R(0, 0, 0, 0)
  assert.deepEqual(T.infoTipPlacement(zero, zero, zero, { dir: 'up', wide: true }),
    { x: 'right', y: 'up', left: null, top: null })
  // A popover wider than its scope cannot fit anywhere: no misleading offsets.
  const wide = T.infoTipPlacement(R(10, 10, 24, 24), R(10, 40, 400, 100), R(0, 0, 300, 400), {})
  assert.deepEqual(wide, { x: 'left', y: 'down', left: null, top: null })
})

test('shared tooltip styles carry the edge-flip alignments', () => {
  assert.match(T.SHARED_CSS, /\.wm-info-pop\.wm-info-flip-x\{left:auto;right:0\}/)
  assert.match(T.SHARED_CSS, /\.wm-info-pop-wide\.wm-info-flip-left\{left:0;right:auto\}/)
})

test('InfoTip keeps its preferred classes where there is no layout to measure', async () => {
  T.$infoOpen.set(null)
  const plain = await renderEl(React.createElement(T.InfoTip, { id: 'wp02-plain', label: 'More', text: 'Hello' }))
  const btn = plain.querySelector('.wm-info-btn')
  await React.act(async () => { btn.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })) })
  await flush(2)
  const pop = plain.querySelector('.wm-info-pop')
  assert.ok(pop, 'click opens the popover')
  assert.equal(pop.classList.contains('wm-info-up'), false)
  assert.equal(pop.classList.contains('wm-info-flip-x'), false)
  assert.equal(pop.getAttribute('style'), null, 'no clamp offsets without layout')
  T.$infoOpen.set(null)
  await flush()

  const edge = await renderEl(React.createElement(T.InfoTip,
    { id: 'wp02-edge', label: 'More', text: 'Hello', dir: 'up', wide: true }))
  const edgeBtn = edge.querySelector('.wm-info-btn')
  await React.act(async () => { edgeBtn.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })) })
  await flush(2)
  const edgePop = edge.querySelector('.wm-info-pop')
  assert.ok(edgePop.classList.contains('wm-info-pop-wide'), 'the wide preference stays a class')
  assert.ok(edgePop.classList.contains('wm-info-up'), 'the up preference stays a class')
  assert.equal(edgePop.classList.contains('wm-info-flip-left'), false)
  assert.equal(edgePop.getAttribute('style'), null)
  T.$infoOpen.set(null)
  await flush()
})

test('ProductShell dismisses a hover-opened tip on Escape without reaching the window closer', async () => {
  T.$infoOpen.set(null)
  T.$ledgerTab.set('overview')
  const container = await renderEl(React.createElement(T.ProductShell, {
    children: React.createElement('main', { className: 'wm-shell' },
      React.createElement('h1', null, 'Page'),
      React.createElement(T.InfoTip, { id: 'wp02-shell', label: 'More', text: 'Methodology' })),
  }))
  await flush(2)
  const btn = container.querySelector('.wm-info-btn')
  await React.act(async () => {
    btn.dispatchEvent(new dom.window.MouseEvent('mouseover', { bubbles: true }))
  })
  await flush(2)
  assert.ok(container.querySelector('.wm-info-pop'), 'hover opens the popover')
  let windowCloses = 0
  const spy = () => { windowCloses += 1 }
  window.addEventListener('keydown', spy)
  try {
    await React.act(async () => {
      container.querySelector('h1').dispatchEvent(
        new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    })
    await flush(2)
    assert.equal(container.querySelector('.wm-info-pop'), null, 'the shell dismisses the tip')
    assert.equal(T.$infoOpen.get(), null)
    assert.equal(windowCloses, 0, 'the ledger closer never fires')
    await React.act(async () => {
      container.querySelector('h1').dispatchEvent(
        new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    })
    await flush(2)
    assert.equal(windowCloses, 1, 'navigation is preserved when no tip is open')
  } finally {
    window.removeEventListener('keydown', spy)
  }
})

test('LedgerPage dismisses an open tip on Escape before closing the page', async () => {
  await resetDom()
  T.$infoOpen.set(null)
  T.$ledgerTab.set('overview')
  const container = await renderEl(React.createElement(T.LedgerPage))
  await flush(4)
  const btn = container.querySelector('.wm-info-btn[aria-controls="wm-info-budgets-overview"]')
  assert.ok(btn, 'the Overview budget help button renders')
  await React.act(async () => {
    btn.dispatchEvent(new dom.window.MouseEvent('mouseover', { bubbles: true }))
  })
  await flush(2)
  assert.ok(container.querySelector('.wm-info-pop'), 'hover opens the tip')
  // Focus outside both scopes: the Escape target is the body, so neither
  // scope capture handler can fire and only the window fallback runs.
  await React.act(async () => {
    document.body.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
  })
  await flush(2)
  assert.equal(container.querySelector('.wm-info-pop'), null, 'the window fallback dismisses the tip first')
  assert.equal(T.$infoOpen.get(), null)
})

test('every shared tooltip string exists in both en and zh and renders', () => {
  for (const key of ['infoLabel', 'costSourceInfo', 'savingsInfo', 'ratesNote', 'budgetHelp', 'memBillingTip']) {
    assert.ok(key in T.I18N.en, `en is missing tooltip key ${key}`)
    assert.ok(key in T.I18N.zh, `zh is missing tooltip key ${key}`)
    assert.equal(typeof T.I18N.zh[key], typeof T.I18N.en[key], `zh type matches en for ${key}`)
    assert.ok(String(T.I18N.en[key]).length > 3, `en copy for ${key} is non-trivial`)
    assert.ok(String(T.I18N.zh[key]).length > 1, `zh copy for ${key} is non-trivial`)
    assert.notEqual(T.I18N.zh[key], T.I18N.en[key], `zh translates ${key}`)
  }
  for (const key of ['unpricedNote', 'cacheMethodInfo']) {
    assert.ok(key in T.I18N.zh, `zh is missing tooltip key ${key}`)
  }
  assert.match(T.I18N.zh.ratesNote, /目录卡/, 'the zh rates note names the catalogue card')
})

test('membership fees are preserved per account; routes are never grouped or suppressed', () => {
  const acct = (id, amount, currency) => ({
    id, plan_id: `${id}-plan`, effective_arrangement: 'subscription',
    fee: { effective: { amount, currency, period: 'month' } }, quota: {},
  })
  // The PR-A layer must not merge a Command Code account into Anthropic or
  // drop its fee: each account keeps its own fee, currencies stay separate.
  const summary = T.membershipSummary([
    acct('commandcode:default', 10, 'USD'),
    acct('openai-codex:default', 20, 'USD'),
    acct('anthropic:default', 160, 'GBP'),
  ])
  assert.equal(summary.total, 3)
  assert.equal(summary.withPlan, 3)
  assert.equal(T.feesLabel(summary), 'USD 30.00/mo + GBP 160.00/mo')
})


test('LedgerPage: ledger rows and totals keep a net cache loss signed', async () => {
  // Greptile P1 at the page level: with the local desktop ledger shown, a
  // write premium that exceeds the read discount must render as a loss in the
  // row and in the "Theoretical net cache savings" total, never as $0.00.
  await resetDom()
  const day = T.dayKey()
  const bucket = {
    input: 100, output: 10, cacheRead: 200, cacheWrite: 1000, calls: 1,
    pricedTokens: 1310, unpricedTokens: 0, cost: 0.002,
    sources: { live: 1310 }, cacheEstimated: false,
    cacheCoveredPrompt: 1300, cacheCoveredRead: 200, cacheExactPrompt: 1300,
    netSavingsPrompt: 1300, netSavings: -1.25,
    model: 'gpt-4o', provider: 'openai', legacy: false,
  }
  T.$view.set('desktop')
  T.$ledger.set({ ...T.emptyLedger(), since: day, days: { [day]: { ['["","openai","gpt-4o",0]']: bucket } } })
  try {
    const container = await renderEl(React.createElement(T.LedgerPage))
    await flush()
    const text = container.textContent
    assert.match(text, /\u2212\$1\.25/, `signed saving in row and total: ${text.slice(0, 300)}`)
    assert.doesNotMatch(text, /\$0\.00(?!\d)/, 'a loss is never rendered as zero')
  } finally {
    await resetDom()
    T.$ledger.set(T.emptyLedger())
    T.$view.set('all')
  }
})

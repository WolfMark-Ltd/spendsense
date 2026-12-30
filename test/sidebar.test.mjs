// Run: bash scripts/node-tests.sh browserless sidebar.test.mjs
//
// Live sidebar regressions — real React, real atoms, synthetic host state.
// The hard requirement under test: the five sections stay mounted and keep
// their DOM positions while live usage refreshes, gaps and returns.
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

const work = mkdtempSync(join(tmpdir(), 'wm-sidebar-'))
process.on('exit', () => rmSync(work, { recursive: true, force: true }))

const entry = join(work, 'entry.mjs')
writeFileSync(entry, `
export { default as plugin, __test as T } from '${join(ROOT, 'desktop', 'plugin.js')}'
export * as React from 'react'
export * as ReactDOMClient from 'react-dom/client'
export { QueryClientProvider, queryClient, host, i18nBackend, gatewayActivationEpoch, __bumpActivation } from '@hermes/plugin-sdk'
`)
const bundle = join(work, 'bundle.mjs')
const esbuild = (await import(pathToFileURL(join(HARNESS_MODULES, 'esbuild', 'lib', 'main.js')).href)).default
await esbuild.build({
  entryPoints: [entry],
  bundle: true,
  format: 'esm',
  platform: 'node',
  outfile: bundle,
  alias: {
    '@hermes/plugin-sdk': join(ROOT, 'test', 'harness', 'real-sdk.mjs'),
    react: join(HARNESS_MODULES, 'react'),
    'react-dom': join(HARNESS_MODULES, 'react-dom'),
  },
  nodePaths: [HARNESS_MODULES],
  logLevel: 'warning',
})

const { JSDOM } = await import(pathToFileURL(join(HARNESS_MODULES, 'jsdom', 'lib', 'api.js')).href)
const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' })
const define = (name, value) => Object.defineProperty(globalThis, name, {
  value, configurable: true, writable: true,
})
define('window', dom.window)
define('document', dom.window.document)
define('navigator', dom.window.navigator)
define('HTMLElement', dom.window.HTMLElement)
define('Node', dom.window.Node)
define('MouseEvent', dom.window.MouseEvent)
define('KeyboardEvent', dom.window.KeyboardEvent)
define('Event', dom.window.Event)
globalThis.IS_REACT_ACT_ENVIRONMENT = true

const lib = await import(pathToFileURL(bundle).href)
const { plugin, T, React, ReactDOMClient, QueryClientProvider, queryClient, host, i18nBackend, __bumpActivation } = lib

const storageSets = []
const intervals = new Set()
// Pre-seeded storage values, read when plugin.register() runs.
const storageSeed = {}
const sessionFixture = (path, extra = {}) => ({
  ok: true, session_id: new URL(path, 'http://localhost').searchParams.get('session_id'),
  recorded_model: 'gpt-4o', recorded_provider: 'openai',
  population: { requested: 'all', satisfied: true },
  totals: { calls: 2, input_tokens: 1200, cache_read_tokens: 4800, cache_write_tokens: 120,
    output_tokens: 300, prompt_tokens: 6120, cache_read_state: 'reported', cache_write_state: 'reported' },
  valuation: { billing: ['charged'], api_expenditure_usd: .021, api_expenditure_basis: 'exact',
    api_equivalent_usd: .123, api_equivalent_basis: 'exact', read_benefit_usd: .004,
    read_benefit_basis: 'billed', read_benefit_calls: 2, read_benefit_tokens: 4800 },
  ...extra
})
const fixtureRest = async path => path.startsWith('/session/summary?') ? sessionFixture(path) : { ok: true }
const makeCtx = () => ({
  rest: fixtureRest,
  storage: {
    get: (k, d) => (k in storageSeed ? storageSeed[k] : d),
    set: (k, v) => { storageSets.push([k, v]) },
    delete() {},
  },
  register() {}, registerMany() {}, onDispose() {}, onEvent: () => () => {},
  setTimeout: (fn) => { const t = setTimeout(fn, 0); return () => clearTimeout(t) },
  setInterval: (fn, ms) => {
    if (ms !== 250) return () => {}
    const t = setInterval(fn, ms)
    intervals.add(t)
    return () => { clearInterval(t); intervals.delete(t) }
  },
  addEventListener: () => () => {},
  os: {}, pet: null, i18n: { register() {}, t: key => key },
})
plugin.register(makeCtx())

// --- fixtures ---------------------------------------------------------------
const liveUsage = (over = {}) => ({
  input: 1200, output: 300, cache_read: 4800, cache_write: 120, calls: 2,
  model: 'gpt-4o', ...over,
})
// Conversation totals as the ledger stores them: tokens reconcile exactly.
const histBucket = (over = {}) => ({
  input: 328500, output: 57100, cacheRead: 1000000, cacheWrite: 0, calls: 57,
  pricedTokens: 1385600, unpricedTokens: 0, cost: 1.234,
  sources: { bundled: 1385600 }, model: 'gpt-4o', provider: 'openai',
  foreignSlug: null, cacheEstimated: false, cacheSource: 'exact',
  netSavingsPrompt: 1328500, netSavings: 0.5,
  firstAt: Date.now() - 3600_000, ...over,
})

const resetHost = () => {
  T.setRest(fixtureRest)
  host.state.focusedSessionId.set(null)
  host.state.focusedStoredSessionId.set(null)
  host.state.focusedUsage.set(null)
  host.state.model.set('')
  T.$ledger.set(T.emptyLedger())
  T.$ratesOpen.set(false)
  T.$infoOpen.set(null)
  T.resetStableLive()
  queryClient.clear()
}

const roots = []
const renderMeter = async () => {
  const container = document.createElement('div')
  document.body.appendChild(container)
  const root = ReactDOMClient.createRoot(container)
  roots.push(root)
  await React.act(async () => {
    root.render(React.createElement(QueryClientProvider, { client: queryClient },
      React.createElement(T.Meter, {})))
  })
  return container
}

const flush = async (times = 6) => {
  await React.act(async () => {
    for (let i = 0; i < times; i += 1) {
      await new Promise(resolve => setTimeout(resolve, 0))
    }
  })
}

const openTip = async (container, id) => {
  const button = container.querySelector(`[aria-controls="wm-info-${id}"]`)
  assert.ok(button, `missing ${id} disclosure`)
  await React.act(async () => button.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })))
  return container.querySelector(`#wm-info-${id}`).textContent
}

const sectionsOf = container => ({
  head: container.querySelector('.wm-meter-head'),
  cards: [...container.querySelectorAll('.wm-meter-sections .wm-card')],
})

// Structural equality would pass for rebuilt lookalikes; node retention
// needs the same count plus strict identity per card.
const assertSameCards = (actual, expected, msg) => {
  assert.equal(actual.length, expected.length, `${msg} (same card count)`)
  actual.forEach((card, i) => assert.equal(card, expected[i], `${msg} [${i}]`))
}

after(() => {
  queryClient.clear()
  for (const t of intervals) clearInterval(t)
  dom.window.close()
})
test.afterEach(async () => {
  while (roots.length) {
    const root = roots.pop()
    try { await React.act(async () => { root.unmount() }) } catch { /* already gone */ }
  }
  document.body.innerHTML = ''
  resetHost()
})

// --- the five sections --------------------------------------------------------
test('live usage renders all five sections with labelled values', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const { head, cards } = sectionsOf(container)
  assert.ok(head, 'identity header renders')
  assert.equal(cards.length, 4, 'cost, composition, gauge and rates cards render')
  const figure = container.querySelector('.wm-kpi-figure')
  assert.ok(figure && figure.textContent !== '—', `cost figure renders: ${figure?.textContent}`)
  assert.equal(container.querySelector('.wm-scope-chip').textContent, 'scopeSession')
  assert.match(container.textContent, /estimatedActualCost/)
  assert.match(container.textContent, /promptMix/)
  const legendValues = [...container.querySelectorAll('.wm-legend-value')].map(el => el.textContent)
  assert.ok(legendValues.includes('1.2k'), `fresh input labelled: ${legendValues}`)
  assert.ok(legendValues.includes('4.8k'), `cache read labelled: ${legendValues}`)
  const ring = container.querySelector('.wm-ring')
  assert.ok(ring, 'cache ring renders')
  assert.match(ring.getAttribute('aria-label'), /78%/)
  const toggle = container.querySelector('.wm-rates-toggle')
  assert.ok(toggle, 'rates toggle renders')
  assert.equal(toggle.getAttribute('aria-expanded'), 'false')
  assert.equal(container.querySelector('#wm-rates-body'), null)
})

test('a transient gap keeps every section mounted and marks the reading stale', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const before = sectionsOf(container)
  const figureBefore = container.querySelector('.wm-kpi-figure').textContent
  assert.equal(before.cards.length, 4)

  T.setRest(async () => { throw new Error('offline') })
  await React.act(async () => queryClient.invalidateQueries())
  host.state.focusedUsage.set(null)
  await flush()
  const during = sectionsOf(container)
  assert.equal(during.head, before.head, 'header node is retained')
  assertSameCards(during.cards, before.cards, 'all four cards keep their DOM nodes')
  assert.match(container.textContent, /meterUpdating/)
  assert.ok(container.querySelector('.wm-meter-sections.wm-stale'), 'stale readings are dimmed')
  assert.equal(container.querySelector('.wm-kpi-figure').textContent, figureBefore,
    'the retained figure does not flash to a placeholder')

  T.setRest(fixtureRest)
  await React.act(async () => queryClient.invalidateQueries())
  host.state.focusedUsage.set(liveUsage({ input: 2400, calls: 3 }))
  await flush()
  const afterGap = sectionsOf(container)
  assert.equal(afterGap.head, before.head, 'header node survives the round trip')
  assertSameCards(afterGap.cards, before.cards, 'cards survive the round trip')
  assert.doesNotMatch(container.textContent, /meterUpdating/)
  assert.match(container.textContent, /meterLive/)
})

test('completed and reopened sessions keep the same meter despite contradictory local totals', async () => {
  resetHost()
  host.state.focusedSessionId.set('runtime')
  host.state.focusedStoredSessionId.set('saved')
  const led = T.emptyLedger()
  led.sessions.saved = histBucket({ calls: 999, cost: 999, provider: 'wrong' })
  T.$ledger.set(led)
  host.state.focusedUsage.set(liveUsage({calls: 700, cost_usd: 99}))
  const container = await renderMeter()
  await flush()
  const cards = sectionsOf(container).cards
  const figures = () => cards.map(node => node.textContent)
  const before = figures()
  assert.equal(container.querySelector('.wm-kpi-figure').textContent, '$0.021')
  assert.doesNotMatch(container.textContent, /999|wrong|scopeLocal|scopeConversation/)
  host.state.focusedUsage.set(null)
  await flush()
  assert.match(container.textContent, /meterRecorded/)
  assertSameCards(sectionsOf(container).cards, cards, 'completion')
  assert.deepEqual(figures(), before)
  host.state.focusedSessionId.set('reopened')
  await flush()
  assert.deepEqual(sectionsOf(container).cards.map(node => node.textContent), before)
})

test('an unavailable new session never inherits the last verified reading', async () => {
  resetHost()
  host.state.focusedSessionId.set('first')
  const container = await renderMeter()
  await flush()
  assert.ok(container.querySelector('.wm-kpi-figure'))
  T.setRest(async () => { throw new Error('offline') })
  host.state.focusedSessionId.set('second')
  await flush()
  assert.equal(container.querySelector('.wm-kpi-figure'), null)
  assert.match(container.textContent, /meterUnavailable/)
})

test('included work leads with a plain equivalent label while qualifiers stay in the tooltip', async () => {
  resetHost()
  host.state.focusedSessionId.set('included')
  T.setRest(async path => {
    const payload = sessionFixture(path)
    Object.assign(payload.valuation, { billing: ['included'], api_expenditure_usd: 0 })
    return payload
  })
  const container = await renderMeter()
  await flush()
  assert.match(container.textContent, /apiEquivalent/)
  assert.doesNotMatch(container.textContent, /meterIncluded/)
  assert.equal(container.querySelector('.wm-kpi-figure').textContent, '$0.123')
  assert.match(await openTip(container, 'cost-source'), /includedUsageNote/)
  T.setRest(async path => {
    const payload = sessionFixture(path)
    Object.assign(payload.valuation, { api_expenditure_basis: 'incomplete', api_expenditure_reason: 'write_rate_missing' })
    return payload
  })
  host.state.focusedSessionId.set('partial')
  T.$infoOpen.set(null)
  await flush()
  assert.doesNotMatch(container.textContent, /unpricedWrites/)
  assert.equal(container.querySelector('.wm-kpi-figure').textContent, '$0.021')
  assert.match(await openTip(container, 'cost-source'), /unpricedWrites/)
  for (const [id, billing, amount, reported, label, figure] of [
    ['included-zero', 'included', 0, false, 'estimatedUsage', '$0.00'],
    ['calculated', 'charged', .021, false, 'estimatedActualCost', '$0.021'],
    ['reported', 'charged', .021, true, 'actualCost', '$0.021'],
    ['effective', 'charged', null, false, 'estimatedActualCost', '$0.045'],
  ]) {
    T.setRest(async path => {
      const payload = sessionFixture(path)
      Object.assign(payload.valuation, { billing: [billing], api_equivalent_usd: null,
        api_expenditure_usd: amount, api_expenditure_reported: reported,
        provider_effective_usd: .045, provider_effective_basis: 'incomplete' })
      return payload
    })
    host.state.focusedSessionId.set(id)
    T.$infoOpen.set(null)
    await flush()
    assert.ok(container.textContent.includes(label), id)
    assert.equal(container.querySelector('.wm-kpi-figure').textContent, figure, id)
  }
})

test('published expenditure range keeps both endpoints and uncertain counters qualify the figure', async () => {
  resetHost()
  host.state.focusedSessionId.set('range')
  T.setRest(async path => {
    const payload = sessionFixture(path)
    if (payload.session_id === 'range') payload.valuation.api_expenditure_usd_high = .045
    else payload.totals.cache_write_state = 'unknown'
    return payload
  })
  const container = await renderMeter()
  await flush()
  assert.equal(container.querySelector('.wm-kpi-figure').textContent, '$0.021–$0.045')
  host.state.focusedSessionId.set('unknown')
  await flush()
  assert.doesNotMatch(container.textContent, /sidebarCostPartial/)
  assert.match(await openTip(container, 'cost-source'), /sidebarCostPartial/)
})

test('native write assumption stays in pricing detail and mixed plans are visible', async () => {
  resetHost()
  host.state.focusedSessionId.set('estimate')
  T.setRest(async path => {
    const payload = sessionFixture(path)
    Object.assign(payload.valuation, { billing: ['charged', 'included'],
      api_expenditure_basis: 'estimated', native_write_total_assumed: true })
    return payload
  })
  const el = await renderMeter()
  await flush()
  assert.equal(el.querySelector('.wm-kpi-figure').textContent, '$0.021')
  assert.doesNotMatch(el.textContent, /meterIncludesPlan/)
  assert.doesNotMatch(el.textContent, /nativeWriteAssumption|sidebarCostPartial/)
  const detail = await openTip(el, 'cost-source')
  assert.match(detail, /nativeWriteAssumption/)
  assert.match(detail, /meterIncludesPlan/)
})

test('tested write semantics stay in detail and never turn an estimate into a receipt', async () => {
  resetHost()
  host.state.focusedSessionId.set('tested-write')
  T.setRest(async path => {
    const payload = sessionFixture(path)
    Object.assign(payload.valuation, { api_expenditure_basis: 'estimated', native_write_total_tested: true })
    return payload
  })
  const el = await renderMeter()
  await flush()
  assert.match(el.textContent, /estimatedActualCost/)
  assert.doesNotMatch(el.textContent, /nativeWriteTested|nativeWriteAssumption|time out and retry/)
  const detail = await openTip(el, 'cost-source')
  assert.match(detail, /nativeWriteTested/)
  assert.doesNotMatch(detail, /nativeWriteAssumption/)
})

test('rounded hit-rate residual is unclassified rather than a measured write', () => {
  const bucket = T.readUsage({input: 500, prompt: 1000, output: 0, calls: 1, cache_hit_pct: 40})
  assert.equal(bucket.cacheWriteEvidence, 'derived')
  const rows = T.tokenRows(key => key, bucket, false, null)
  assert.equal(rows.find(row => row.key === 'cw').value, '—',
    'the normal figure uses a dash instead of a technical unknown label')
  const shares = T.compositionShares(bucket)
  assert.equal(shares.write, 0)
  assert.equal(shares.unknown, 100)
  assert.equal(shares.prompt, 1000)
})

test('a priced zero renders as $0.00 while a partial zero with unpriced remainder stays unavailable', async () => {
  resetHost()
  host.state.focusedSessionId.set('free-session')
  const freePayload = path => {
    const payload = sessionFixture(path)
    Object.assign(payload.valuation, { billing: ['charged'], api_expenditure_usd: 0,
      api_expenditure_basis: 'partial', api_equivalent_usd: 0, api_equivalent_basis: 'exact' })
    return payload
  }
  T.setRest(async path => { const payload = freePayload(path); payload.totals.unpriced_tokens = 0; return payload })
  const container = await renderMeter()
  await flush()
  assert.equal(container.querySelector('.wm-kpi-figure').textContent, '$0.00')
  T.setRest(async path => { const payload = freePayload(path); payload.totals.unpriced_tokens = 500; return payload })
  host.state.focusedSessionId.set('partial-zero')
  await flush()
  assert.equal(container.querySelector('.wm-kpi-figure').textContent, '—')
})

test('an exact backend zero cache-read benefit remains distinct from unavailable', async () => {
  resetHost()
  host.state.focusedSessionId.set('runtime-zero')
  host.state.focusedStoredSessionId.set('stored-zero')
  const originalRest = T.getRest()
  T.setRest(async path => path.startsWith('/session/summary?') ? {
    ok: true, session_id: 'runtime-zero',
    population: { requested: 'all', satisfied: true, separable: false },
    totals: { calls: 1, input_tokens: 100, output_tokens: 10, prompt_tokens: 120,
      cache_read_tokens: 20, cache_write_tokens: 0,
      cache_read_state: 'reported', cache_write_state: 'reported', unpriced_tokens: 0 },
    valuation: { read_benefit_usd: 0, read_benefit_basis: 'exact',
      read_benefit_calls: 1, read_benefit_tokens: 20 }
  } : { rate: null })
  const ledger = T.emptyLedger()
  ledger.sessions['stored-zero'] = histBucket({
    input: 100, output: 10, cacheRead: 20, cacheWrite: 0, calls: 1,
    pricedTokens: 130, unpricedTokens: 0, cost: 0.001,
    sources: { live: 130 }, cacheEstimated: false, cacheSource: 'exact',
    cacheCoveredPrompt: 120, cacheCoveredRead: 20, cacheExactPrompt: 120,
    netSavingsPrompt: 120, netSavings: 0,
  })
  T.$ledger.set(ledger)
  const container = await renderMeter()
  await flush()
  try {
    const saved = container.querySelector('[data-kind="saved"] .wm-metric-value')
    assert.equal(saved.textContent, '$0.00')
    assert.doesNotMatch(container.querySelector('.wm-gauge-stats').textContent, /savedNotEstablished/)
  } finally {
    T.restoreRest(originalRest)
  }
})

test('a proven session summary renders the cache-read benefit with coverage in its tooltip', async () => {
  resetHost()
  const requests = []
  const originalRest = T.getRest()
  const previousTranslate = i18nBackend.t
  i18nBackend.t = (key, ...args) => {
    const value = T.I18N.en[key]
    return typeof value === 'function' ? value(...args) : value ?? key
  }
  T.setRest(async path => {
    requests.push(path)
    if (path.startsWith('/session/summary?')) return {
      ok: true, session_id: 'summary-session', recorded_provider: 'openai', recorded_model: 'gpt-4o',
      population: { requested: 'all', satisfied: true, separable: false },
      totals: { calls: 2, input_tokens: 100, output_tokens: 10, prompt_tokens: 200,
        cache_read_tokens: 100, cache_write_tokens: 0,
        cache_read_state: 'reported', cache_write_state: 'reported', unpriced_tokens: 0 },
      valuation: { api_equivalent_usd: .001, api_equivalent_basis: 'exact',
        read_benefit_usd: .005, read_benefit_basis: 'exact', read_benefit_calls: 1, read_benefit_tokens: 100,
        savings_usd: 0, savings_usd_high: null, savings_basis: 'exact', coverage: 1,
        covered_calls: 1, excluded_calls: 0, cache_hit_rate: 0, cache_hit_rate_basis: 'all_calls' }
    }
    return { rate: null }
  })
  host.state.model.set('gpt-4o')
  queryClient.setQueryData(T.catalogQuery('summary-session', 'gpt-4o', false).queryKey,
    { model: 'gpt-4o', provider: 'openai' })
  host.state.focusedSessionId.set('summary-session')
  const container = await renderMeter()
  await flush()
  try {
    assert.ok(requests.some(path => path.startsWith('/session/summary?') &&
      path.includes('session_id=summary-session') && path.includes('population=all')),
    `session summary request: ${requests}`)
    assert.equal(container.querySelector('.wm-scope-chip').textContent, 'This session · all recorded calls')
    assert.equal(container.querySelector('.wm-model').textContent, 'GPT 4o',
      'the active Desktop route is retained instead of empty backend filter echoes')
    assert.equal(container.querySelector('.wm-provider-badge').textContent, 'openai',
      'the separately resolved active route provider remains visible')
    const benefitFigure = container.querySelector('[data-kind="saved"] .wm-metric-value')
    assert.equal(benefitFigure.textContent, '$0.0050', 'the benefit figure renders bare with no qualifier')
    assert.equal(benefitFigure.querySelector('[data-certainty]'), null,
      'rule 62: no certainty pill beside the benefit')
    assert.doesNotMatch(benefitFigure.textContent, /[+≈]/, 'no legacy figure markers survive')
    assert.equal(container.querySelectorAll('[data-kind="saved"]').length, 1,
      'the session read benefit appears once')
    assert.doesNotMatch(container.textContent, /1 of 1 calls|100 read tokens|readBenefitUsageLink/,
      'coverage details and the Usage link stay out of the normal pane')
    const benefitTip = await openTip(container, 'read-benefit')
    assert.match(benefitTip, /API-equivalent cache-read benefit for this session/)
    assert.match(benefitTip, /1 of 2 calls · 100 read tokens/)
    assert.match(container.querySelector('.wm-kpi-figure').textContent, /\$0\.0010/)
    // Shared layout rule (#Rates-panel): the panel renders in Session scope
    // too, from the same view.rates all scopes populate. It starts collapsed
    // and opens to the same input/output/cache cells (a multi-route summary
    // resolves route rates like any other scope; the panel names its own
    // unavailable state when nothing resolves).
    const ratesToggle = container.querySelector('.wm-rates-toggle')
    assert.ok(ratesToggle, 'the Rates panel renders in Session scope')
    assert.equal(ratesToggle.getAttribute('aria-expanded'), 'false',
      'the Rates panel starts collapsed in Session scope')
    await React.act(async () => {
      ratesToggle.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
    })
    await flush(2)
    const ratesBody = container.querySelector('#wm-rates-body')
    assert.ok(ratesBody, 'the Rates panel opens in Session scope')
    const rateCells = [...ratesBody.querySelectorAll('.wm-rate-cell .wm-metric-value')]
      .map(el => el.textContent)
    assert.equal(rateCells.length, 3, `input/output/cache cells: ${rateCells}`)
    assert.ok(rateCells.every(v => v.startsWith('$') || v === '—'),
      `cells carry values: ${rateCells}`)
    assert.equal(container.querySelector('.wm-ring').getAttribute('aria-label'), 'Weighted cache hit: 50%',
      'the ring reports the all-calls rate of its own totals (100 read of 200 prompt)')
  } finally {
    T.restoreRest(originalRest)
    i18nBackend.t = previousTranslate
  }
})

test('a focused session shows its recorded model and provider, not the host default', async () => {
  resetHost()
  const originalRest = T.getRest()
  const previousTranslate = i18nBackend.t
  i18nBackend.t = (key, ...args) => {
    const value = T.I18N.en[key]
    return typeof value === 'function' ? value(...args) : value ?? key
  }
  T.setRest(async path => {
    if (path.startsWith('/session/summary?')) return {
      ok: true, session_id: 'identity-session', recorded_provider: 'nous', recorded_model: 'deepseek/deepseek-v4.1-flash-1017',
      population: { requested: 'all', satisfied: true, separable: false },
      totals: { calls: 4, input_tokens: 34300, output_tokens: 514, prompt_tokens: 118100,
        cache_read_tokens: 83800, cache_write_tokens: 0,
        cache_read_state: 'reported', cache_write_state: 'reported', unpriced_tokens: 0 },
      valuation: { api_equivalent_usd: .0079, api_equivalent_basis: 'exact',
        savings_usd: 0, savings_usd_high: null, savings_basis: 'exact', coverage: 1,
        covered_calls: 4, excluded_calls: 0, cache_hit_rate: .93, cache_hit_rate_basis: 'reported_calls' }
    }
    return { rate: null }
  })
  // The host's selected model is the later default; this conversation was
  // recorded on a different route and must keep its own identity.
  host.state.model.set('z-ai/glm-5.3-flash')
  // A cached catalogue payload for the default model is present, so a
  // provider resolved from the default model would win if the code let it.
  queryClient.setQueryData(T.catalogQuery('identity-session', 'z-ai/glm-5.3-flash', false).queryKey,
    { model: 'z-ai/glm-5.3-flash', provider: 'commandcode', providers: [] })
  const ledger = T.emptyLedger()
  ledger.sessions['identity-conversation'] = histBucket({
    input: 34300, output: 514, cacheRead: 83800, cacheWrite: 0, calls: 4,
    pricedTokens: 118614, model: 'deepseek/deepseek-v4.1-flash-1017', provider: 'nous',
    sources: { bundled: 118614 }
  })
  T.$ledger.set(ledger)
  host.state.focusedSessionId.set('identity-session')
  host.state.focusedStoredSessionId.set('identity-conversation')
  const container = await renderMeter()
  await flush()
  try {
    assert.equal(container.querySelector('.wm-scope-chip').textContent, 'This session · all recorded calls')
    assert.equal(container.querySelector('.wm-model').title, 'deepseek/deepseek-v4.1-flash-1017',
      'the recorded conversation model survives the backend summary')
    assert.equal(container.querySelector('.wm-model').textContent, 'DeepSeek V4.1 Flash 1017')
    assert.equal(container.querySelector('.wm-provider-badge').getAttribute('title'),
      'Serving provider: nous', 'the recorded route survives the backend summary')
  } finally {
    T.restoreRest(originalRest)
    i18nBackend.t = previousTranslate
  }
})

test('the cache ring and the prompt mix share one population', async () => {
  resetHost()
  const originalRest = T.getRest()
  const previousTranslate = i18nBackend.t
  i18nBackend.t = (key, ...args) => {
    const value = T.I18N.en[key]
    return typeof value === 'function' ? value(...args) : value ?? key
  }
  T.setRest(async path => {
    if (path.startsWith('/session/summary?')) return {
      ok: true, session_id: 'mix-session',
      population: { requested: 'all', satisfied: true, separable: false },
      totals: { calls: 4, input_tokens: 34300, output_tokens: 514, prompt_tokens: 118100,
        cache_read_tokens: 83800, cache_write_tokens: 0,
        cache_read_state: 'reported', cache_write_state: 'reported', unpriced_tokens: 0 },
      valuation: { api_equivalent_usd: .0079, api_equivalent_basis: 'exact',
        savings_usd: 0, savings_usd_high: null, savings_basis: 'exact', coverage: 1,
        covered_calls: 4, excluded_calls: 0,
        // Proven-cache calls only: the cold-start call (read = 0) is excluded
        // there, so this rate must not drive a gauge sitting beside the mix.
        cache_hit_rate: .93, cache_hit_rate_basis: 'reported_calls' }
    }
    return { rate: null }
  })
  host.state.focusedSessionId.set('mix-session')
  const container = await renderMeter()
  await flush()
  try {
    const legend = [...container.querySelectorAll('.wm-legend-value')].map(el => el.textContent)
    assert.equal(legend[0], '34.3k', `fresh input legend: ${legend}`)
    assert.equal(legend[1], '83.8k', `cache read legend: ${legend}`)
    // 83,800 read tokens over 118,100 prompt tokens — the mix's own arithmetic.
    assert.equal(container.querySelector('.wm-ring-text').textContent, '71%')
    assert.equal(container.querySelector('.wm-ring').getAttribute('aria-label'), 'Weighted cache hit: 71%')
  } finally {
    T.restoreRest(originalRest)
    i18nBackend.t = previousTranslate
  }
})

test('an unreported cache-read counter stays unavailable instead of 0%', async () => {
  resetHost()
  const originalRest = T.getRest()
  T.setRest(async path => {
    if (path.startsWith('/session/summary?')) return {
      ok: true, session_id: 'unknown-read-session',
      population: { requested: 'all', satisfied: true, separable: false },
      totals: { calls: 2, input_tokens: 900, output_tokens: 40, prompt_tokens: 900,
        cache_read_tokens: 0, cache_write_tokens: 0,
        cache_read_state: 'unknown', cache_write_state: 'unknown', unpriced_tokens: 0 },
      valuation: { api_equivalent_usd: .001, api_equivalent_basis: 'exact',
        savings_usd: null, savings_usd_high: null, savings_basis: 'indeterminate', coverage: 0,
        covered_calls: 0, excluded_calls: 2, cache_hit_rate: null }
    }
    return { rate: null }
  })
  host.state.focusedSessionId.set('unknown-read-session')
  const container = await renderMeter()
  await flush()
  try {
    assert.equal(container.querySelector('.wm-ring-text').textContent, '—',
      'a zero with no reported read counter is not a measured miss')
    assert.doesNotMatch(container.querySelector('.wm-ring').getAttribute('aria-label'), /: 0%/)
  } finally {
    T.restoreRest(originalRest)
  }
})

test('a backend API-equivalent range keeps both endpoints in the pane and chip formatter', async () => {
  resetHost()
  const originalRest = T.getRest()
  T.setRest(async path => {
    if (path.startsWith('/session/summary?')) return {
      ok: true, session_id: 'range-summary-session',
      population: { requested: 'all', satisfied: true, separable: false },
      totals: { calls: 1, input_tokens: 100, output_tokens: 10, prompt_tokens: 200,
        cache_read_tokens: 100, cache_write_tokens: 0,
        cache_read_state: 'reported', cache_write_state: 'reported', unpriced_tokens: 0 },
      valuation: { api_equivalent_usd: .202, api_equivalent_usd_high: .502,
        api_equivalent_basis: 'range', savings_usd: 0, savings_usd_high: null,
        savings_basis: 'exact', coverage: 1, covered_calls: 1, excluded_calls: 0,
        cache_hit_rate: .5, cache_hit_rate_basis: 'all_calls' }
    }
    return { rate: null }
  })
  host.state.model.set('gpt-4o')
  queryClient.setQueryData(T.catalogQuery('range-summary-session', 'gpt-4o', false).queryKey,
    { model: 'gpt-4o', provider: 'openai' })
  host.state.focusedSessionId.set('range-summary-session')
  const meter = await renderMeter()
  await flush()
  try {
    assert.match(meter.querySelector('.wm-kpi-figure').textContent, /^\$0\.202–\$0\.502$/)
    assert.equal(T.apiEquivalentDisplay({ cost: 2, costSource: 'backend_summary', costBasis: 'indeterminate', costPartial: true }), '$2.00')
    assert.equal(T.apiEquivalentDisplay({ cost: 2, costSource: 'local', costPartial: true }), '$2.00')
    assert.equal(T.sidebarCostDisplay({cost: 0, costHigh: 1, costBasis: 'range', costPartial: true}), '$0.00–$1.00')
    assert.equal(T.sidebarCostDisplay({cost: 0, costPartial: true}), '—')
    assert.match(T.apiEquivalentDisplay({ cost: .202, costHigh: .502, costSource: 'backend_summary',
      costBasis: 'range', costPartial: true }), /^\$0\.202–\$0\.502$/)
    assert.equal(T.apiEquivalentDisplay({ cost: 0, costPartial: true,
      bucket: { unpricedTokens: 5, unpricedCalls: 0 } }), '—')
    assert.equal(T.apiEquivalentDisplay({ cost: 0, costPartial: true,
      bucket: { unpricedTokens: 0, unpricedCalls: 0 } }), '$0.00')
    assert.equal(T.budgetLevel(11, { enabled: true, amount: 10, thresholds: [50, 80, 100] },
      true, 'incomplete'), 'unavailable')
    assert.equal(T.budgetLevel(11, { enabled: true, amount: 10, thresholds: [50, 80, 100] },
      true, 'lower_bound'), 'exceeded')
    assert.equal(T.budgetLevel(11, { enabled: true, amount: 10, thresholds: [50, 80, 100] },
      true, 'incomplete', true), 'exceeded')
    assert.equal(T.budgetLevel(8, { enabled: true, amount: 10, thresholds: [50, 80, 100] },
      true, 'incomplete', true), 'warning')
    assert.equal(T.budgetLevel(2, { enabled: true, amount: 10, thresholds: [50, 80, 100] },
      true, 'incomplete', true), 'unavailable')
  } finally {
    T.restoreRest(originalRest)
  }
})

test('a refused population never falls through to desktop accounting', async () => {
  resetHost()
  host.state.focusedSessionId.set('refused')
  host.state.focusedUsage.set(liveUsage())
  T.setRest(async path => sessionFixture(path, { population: { requested: 'main', satisfied: true } }))
  const container = await renderMeter()
  await flush()
  assert.equal(container.querySelector('.wm-kpi-figure'), null)
  assert.match(container.textContent, /meterUnavailable/)
})

test('a bounded read benefit keeps the direction in its existing info control', async () => {
  resetHost()
  const container = document.createElement('div')
  document.body.appendChild(container)
  const root = ReactDOMClient.createRoot(container)
  roots.push(root)
  const view = {
    bucket: { input: 100, output: 10, cacheRead: 50, cacheWrite: 0, calls: 2 },
    cacheHitPct: 50, savedSource: 'backend_summary', fromHistory: true,
    readBenefit: { available: true, value: 1.5, basis: 'lower_bound',
      calls: 1, tokens: 50, total: 2, partial: true },
  }
  await React.act(async () => {
    root.render(React.createElement(T.CacheGauge, { t: key => key, view }))
  })
  const saved = container.querySelector('[data-kind="saved"] .wm-metric-value')
  assert.equal(saved.textContent, '$1.50')
  await React.act(async () => {
    container.querySelector('[aria-controls="wm-info-read-benefit"]').click()
  })
  assert.match(container.textContent, /savedLowerBoundNote/)
  assert.equal(saved.querySelector('[data-certainty="partial"]'), null,
    'bounds carry their own meaning and take no chip')
})

test('an empty verified result never adopts a non-empty host frame', async () => {
  resetHost()
  host.state.focusedSessionId.set('empty')
  host.state.focusedUsage.set(liveUsage())
  T.setRest(async path => sessionFixture(path, { totals: { calls: 0 } }))
  const container = await renderMeter()
  await flush()
  assert.ok(container.querySelector('.wm-meter-empty'))
})

test('a fresh session shows the stable empty state', async () => {
  resetHost()
  T.setRest(async path => sessionFixture(path, { totals: { calls: 0 } }))
  host.state.focusedSessionId.set('brand-new')
  const container = await renderMeter()
  await flush()
  assert.match(container.textContent, /empty/)
  assert.equal(container.querySelector('.wm-meter-sections'), null)
  T.setRest(fixtureRest)
  await React.act(async () => queryClient.invalidateQueries())
  host.state.focusedUsage.set(liveUsage())
  await flush()
  assert.equal(sectionsOf(container).cards.length, 4)
})

// --- rates panel ---------------------------------------------------------------
// --- context legend -------------------------------------------------------------
test('the context usage row renders in both scopes when the runtime frame carries it', async () => {
  resetHost()
  const originalRest = T.getRest()
  const previousTranslate = i18nBackend.t
  i18nBackend.t = (key, ...args) => {
    const value = T.I18N.en[key]
    return typeof value === 'function' ? value(...args) : value ?? key
  }
  // Conversation scope: the frame's own context figure.
  host.state.focusedSessionId.set('ctx-session')
  host.state.focusedUsage.set(liveUsage({
    context_percent: 10, context_used: 105000, context_max: 1048576 }))
  let container = await renderMeter()
  await flush()
  try {
    // Locate by the rendered figure (the harness passes i18n keys through,
    // so a label-string match would not be translation-independent).
    const convRow = [...container.querySelectorAll('.wm-legend-item')]
      .find(el => /105\.0k\/1\.05M/.test(el.textContent))
    assert.ok(convRow, 'the context legend row renders in Conversation scope')
    assert.match(convRow.textContent, /10% · 105\.0k\/1\.05M/,
      `the agent's context usage: ${convRow.textContent}`)
  } finally {
    resetHost()
  }
  // Session scope: the same row must survive the backend-summary view, which
  // passes the runtime frame straight through as view.usage.
  T.setRest(async path => {
    if (path.startsWith('/session/summary?')) return {
      ok: true, session_id: 'ctx-session',
      population: { requested: 'all', satisfied: true, separable: false },
      totals: { calls: 2, input_tokens: 1200, output_tokens: 300,
        cache_read_tokens: 4800, cache_write_tokens: 0,
        cache_read_state: 'reported', cache_write_state: 'unknown', unpriced_tokens: 0,
        prompt_tokens: 6000 },
      valuation: { api_equivalent_usd: .001, api_equivalent_basis: 'exact',
        read_benefit_usd: .005, read_benefit_basis: 'exact', read_benefit_calls: 1,
        read_benefit_tokens: 4800, savings_usd: null, savings_basis: 'indeterminate',
        savings_bound_reason: 'write_rate_missing', covered_calls: 1, excluded_calls: 0,
        cache_hit_rate: .8, cache_hit_rate_basis: 'reported_calls' }
    }
    return { rate: null }
  })
  host.state.focusedSessionId.set('ctx-session')
  host.state.focusedUsage.set(liveUsage({
    context_percent: 10, context_used: 105000, context_max: 1048576 }))
  try {
    container = await renderMeter()
    await flush()
    assert.equal(container.querySelector('.wm-scope-chip').textContent,
      'This session · all recorded calls')
    const sessRow = [...container.querySelectorAll('.wm-legend-item')]
      .find(el => /105\.0k\/1\.05M/.test(el.textContent))
    assert.ok(sessRow, 'the context legend row renders in Session scope too')
    assert.match(sessRow.textContent, /10% · 105\.0k\/1\.05M/,
      `the agent's context usage survives the backend summary: ${sessRow.textContent}`)
  } finally {
    T.restoreRest(originalRest)
    i18nBackend.t = previousTranslate
  }
})

test('rates stay collapsed by default and survive refreshes once open', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const toggle = container.querySelector('.wm-rates-toggle')
  assert.equal(toggle.getAttribute('aria-expanded'), 'false')

  await React.act(async () => {
    toggle.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
  })
  await flush(2)
  assert.equal(toggle.getAttribute('aria-expanded'), 'true')
  const body = container.querySelector('#wm-rates-body')
  assert.ok(body, 'rates body opens')
  const cells = [...body.querySelectorAll('.wm-rate-cell .wm-metric-value')].map(el => el.textContent)
  assert.equal(cells.length, 3, `input/output/cache cells: ${cells}`)
  assert.ok(cells.every(v => v.startsWith('$') || v === '—'), `cells carry values: ${cells}`)

  host.state.focusedUsage.set(liveUsage({ input: 5000 }))
  await flush()
  assert.equal(toggle.getAttribute('aria-expanded'), 'true', 'refresh does not collapse rates')
  assert.equal(container.querySelector('#wm-rates-body'), body, 'rates body node is retained')
  assert.ok(storageSets.some(([k, v]) => k === 'rates-open' && v === true),
    `expansion persists: ${JSON.stringify(storageSets)}`)
})

test('rates restore open from stored state', async () => {
  resetHost()
  storageSeed['rates-open'] = true
  try {
    plugin.register(makeCtx())
    host.state.focusedSessionId.set('s1')
    host.state.focusedUsage.set(liveUsage())
    const container = await renderMeter()
    await flush()
    const toggle = container.querySelector('.wm-rates-toggle')
    assert.equal(toggle.getAttribute('aria-expanded'), 'true')
    assert.ok(container.querySelector('#wm-rates-body'), 'the stored expansion restores the body')
  } finally {
    delete storageSeed['rates-open']
  }
})

// --- info popovers ---------------------------------------------------------------
test('info popovers open on click and close on Escape', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const buttons = [...container.querySelectorAll('.wm-info-btn')]
  assert.ok(buttons.length >= 3, `info buttons render: ${buttons.length}`)
  const first = container.querySelector('[aria-controls="wm-info-read-benefit"]')
  assert.ok(first, 'the cache-read benefit figure keeps its help tip')
  assert.equal(first.getAttribute('aria-expanded'), 'false')
  assert.equal(container.querySelector('.wm-info-pop'), null)

  await React.act(async () => {
    first.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
  })
  await flush(2)
  assert.equal(first.getAttribute('aria-expanded'), 'true')
  const pop = container.querySelector('#wm-info-read-benefit')
  assert.ok(pop, 'popover opens')
  assert.equal(pop.getAttribute('role'), 'tooltip')
  assert.ok(pop.textContent.length > 0, 'popover content is rendered')

  await React.act(async () => {
    first.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
  })
  await flush(2)
  assert.equal(container.querySelector('.wm-info-pop'), null, 'Escape closes the popover')
  assert.equal(first.getAttribute('aria-expanded'), 'false')
})

test('only one popover opens at a time', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const buttons = [...container.querySelectorAll('.wm-info-btn')]
  await React.act(async () => {
    buttons[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
  })
  await flush(2)
  assert.equal(container.querySelectorAll('.wm-info-pop').length, 1)
  await React.act(async () => {
    buttons[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
  })
  await flush(2)
  const pops = container.querySelectorAll('.wm-info-pop')
  assert.equal(pops.length, 1, 'opening a second tip closes the first')
  assert.equal(buttons[0].getAttribute('aria-expanded'), 'false')
  assert.equal(buttons[1].getAttribute('aria-expanded'), 'true')
})

test('info popovers open on keyboard focus', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const first = container.querySelector('.wm-info-btn')
  await React.act(async () => { first.focus() })
  await flush(2)
  assert.ok(container.querySelector('.wm-info-pop'), 'focus opens the popover')
  await React.act(async () => { first.blur() })
  await flush(2)
  assert.equal(container.querySelector('.wm-info-pop'), null, 'blur closes the popover')
})

for (const [locale, label, wording] of [
  ['en', 'Coverage details', /all recorded prompt tokens for this session/],
  ['zh', '覆盖率说明', /当前会话的缓存读取令牌 ÷ 全部已记录提示词令牌/],
]) {
  test(`session Coverage help opens on focus and explains its scope (${locale})`, async () => {
    resetHost()
    host.state.focusedSessionId.set('s1')
    host.state.focusedUsage.set(liveUsage({
      model: 'deepseek/deepseek-v4.1-flash',
      input: 100000, prompt: 600000, output: 10000, cache_read: 500000, cache_write: 0, calls: 1,
    }))
    const previousTranslate = i18nBackend.t
    i18nBackend.t = (key, ...args) => {
      const value = T.I18N[locale][key]
      return typeof value === 'function' ? value(...args) : value ?? key
    }
    const errors = []
    const recordError = event => errors.push(String(event.error || event.message || event.reason))
    window.addEventListener('error', recordError)
    window.addEventListener('unhandledrejection', recordError)
    try {
      const container = await renderMeter()
      await flush()
      const tipId = 'wm-info-cache-coverage'
      const button = container.querySelector(`[aria-controls="${tipId}"]`)
      assert.ok(button, 'Coverage help button renders')
      assert.equal(button.getAttribute('aria-label'), label)
      assert.equal(button.tabIndex, 0)
      assert.equal(button.getAttribute('aria-expanded'), 'false')

      await React.act(async () => { button.focus() })
      await flush(2)
      assert.equal(document.activeElement, button)
      assert.equal(button.getAttribute('aria-expanded'), 'true')
      assert.equal(button.getAttribute('aria-describedby'), tipId)
      const help = container.querySelector(`#${tipId}`)
      assert.ok(help, 'Coverage help text renders')
      assert.match(help.textContent, wording)

      await React.act(async () => {
        button.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
      })
      await flush(2)
      assert.equal(button.getAttribute('aria-expanded'), 'false')
      assert.equal(container.querySelector(`#${tipId}`), null)
      assert.equal(document.activeElement, button, 'Escape leaves focus on Coverage help')
      assert.deepEqual(errors, [], 'session Coverage help reports no runtime errors')
    } finally {
      window.removeEventListener('error', recordError)
      window.removeEventListener('unhandledrejection', recordError)
      i18nBackend.t = previousTranslate
    }
  })
}

test('a click never toggles shut what hover just opened', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const first = container.querySelector('.wm-info-btn')
  await React.act(async () => {
    first.dispatchEvent(new dom.window.MouseEvent('mouseover', { bubbles: true }))
  })
  await flush(2)
  assert.ok(container.querySelector('.wm-info-pop'), 'hover opens the popover')
  await React.act(async () => {
    first.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
  })
  await flush(2)
  assert.ok(container.querySelector('.wm-info-pop'), 'the following click keeps it open')
  assert.equal(first.getAttribute('aria-expanded'), 'true')
})

test('Escape closes a mouse-opened popover from the focused button', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const first = container.querySelector('.wm-info-btn')
  // Mirror a real mouse click: hover, press, natural focus, release.
  await React.act(async () => {
    first.dispatchEvent(new dom.window.MouseEvent('mouseover', { bubbles: true }))
    first.dispatchEvent(new dom.window.MouseEvent('mousedown', { bubbles: true }))
    first.focus()
    first.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
  })
  await flush(2)
  assert.ok(container.querySelector('.wm-info-pop'), 'the click opens the popover')
  assert.equal(document.activeElement, first, 'the clicked button holds focus')
  await React.act(async () => {
    document.activeElement.dispatchEvent(
      new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
  })
  await flush(2)
  assert.equal(container.querySelector('.wm-info-pop'), null, 'Escape closes it')
  assert.equal(first.getAttribute('aria-expanded'), 'false')
  assert.equal(document.activeElement, first, 'focus stays on the button')
})

test('Escape dismisses a hover-opened tip without reaching the window closer', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const first = container.querySelector('.wm-info-btn')
  await React.act(async () => {
    first.dispatchEvent(new dom.window.MouseEvent('mouseover', { bubbles: true }))
  })
  await flush(2)
  assert.ok(container.querySelector('.wm-info-pop'), 'hover opens the popover')
  assert.notEqual(document.activeElement, first, 'hover alone moves no focus')
  // Escape targets the focused element, not the mouse position: with focus
  // elsewhere in the pane, the button handler cannot fire.
  const figure = container.querySelector('.wm-kpi-figure')
  // A window bubble listener stands in for the ledger page closer.
  let windowCloses = 0
  const spy = () => { windowCloses += 1 }
  window.addEventListener('keydown', spy)
  try {
    await React.act(async () => {
      figure.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    })
    await flush(2)
    assert.equal(container.querySelector('.wm-info-pop'), null, 'the pane dismisses the tip')
    assert.equal(T.$infoOpen.get(), null)
    assert.equal(windowCloses, 0, 'the ledger closer never fires')
    // Plain Escape with no tip open still propagates as before.
    await React.act(async () => {
      figure.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    })
    await flush(2)
    assert.equal(windowCloses, 1, 'navigation is preserved when no tip is open')
  } finally {
    window.removeEventListener('keydown', spy)
  }
})

test('the cache popover carries the coverage breakdown', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const method = container.querySelector('[aria-controls="wm-info-cache-coverage"]')
  assert.ok(method, 'the cache title keeps its coverage help button')
  await React.act(async () => {
    method.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
  })
  await flush(2)
  const pop = container.querySelector('#wm-info-cache-coverage')
  assert.ok(pop, 'the methodology popover opens')
  assert.match(pop.textContent, /cacheMethodInfo/)
  assert.match(pop.textContent, /cacheCoverageLine/, 'the exact/estimated breakdown moved here')
})

test('Coverage has its own keyboard-operable explanation', async () => {
  resetHost()
  host.state.focusedSessionId.set('runtime-coverage')
  host.state.focusedStoredSessionId.set('stored-coverage')
  const ledger = T.emptyLedger()
  ledger.sessions['stored-coverage'] = histBucket({
    input: 100, cacheRead: 200, cacheWrite: 0, calls: 1,
    cacheCoveredPrompt: 300, cacheCoveredRead: 200, cacheExactPrompt: 300,
    netSavingsPrompt: 200,
  })
  T.$ledger.set(ledger)
  const container = await renderMeter()
  await flush()
  const button = container.querySelector('[aria-controls="wm-info-cache-coverage"]')
  assert.ok(button, 'the Coverage value has its own help button')
  assert.equal(button.tagName, 'BUTTON', 'the help trigger is a native keyboard control')
  assert.equal(button.getAttribute('aria-label'), 'coverageHelpLabel')
  await React.act(async () => { button.focus() })
  await flush(2)
  assert.equal(button.getAttribute('aria-expanded'), 'true')
  assert.equal(button.getAttribute('aria-describedby'), 'wm-info-cache-coverage')
  const pop = container.querySelector('#wm-info-cache-coverage')
  assert.equal(pop?.getAttribute('role'), 'tooltip')
  assert.match(pop?.textContent || '', /cacheCoverageHelp/)
})

test('the savings label keeps its methodology tooltip', async () => {
  resetHost()
  host.state.focusedSessionId.set('runtime-9')
  host.state.focusedStoredSessionId.set('stored-9')
  host.state.model.set('gpt-4o')
  const ledger = T.emptyLedger()
  ledger.sessions['stored-9'] = histBucket()
  T.$ledger.set(ledger)
  const container = await renderMeter()
  await flush()
  const savings = container.querySelector('[aria-controls="wm-info-read-benefit"]')
  assert.ok(savings, 'the cache-read figure keeps its info button')
  await React.act(async () => {
    savings.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
  })
  await flush(2)
  const pop = container.querySelector('#wm-info-read-benefit')
  assert.ok(pop, 'the cache-read popover opens')
  assert.match(pop.textContent, /readBenefitBilledExplanation/)
  assert.ok(pop.classList.contains('wm-info-pop-wide'), 'the narrow column gets the wide popover')
  assert.ok(pop.classList.contains('wm-info-up'), 'the low-anchored popover opens upward')
})

test('per-MTok rates never show float artefacts', () => {
  assert.equal(T.fmtRate(3), '$3')
  assert.equal(T.fmtRate(0.3), '$0.3')
  assert.equal(T.fmtRate(0.1 + 0.2), '$0.3')
  assert.equal(T.fmtRate(0.075), '$0.075')
  assert.equal(T.fmtRate(null), '—')
  assert.equal(T.fmtRate(Number.NaN), '—')
})

test('sub-grid positive rates never render as free', () => {
  assert.equal(T.fmtRate(0.00001), '$0.00001')
  assert.equal(T.fmtRate(0.00004), '$0.00004')
  assert.equal(T.fmtRate(0.00005), '$0.0001')
  assert.equal(T.fmtRate(0), '$0')
})

test('the pane root cannot collide with the analytics cache bar', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  assert.ok(container.querySelector('.wm-pane'), 'the pane renders under its own class')
  assert.equal(container.querySelector('.wm-meter'), null)
})

// --- direct component checks ------------------------------------------------------
test('the composition bar labels every part with its share', async () => {
  resetHost()
  const container = document.createElement('div')
  document.body.appendChild(container)
  const root = ReactDOMClient.createRoot(container)
  roots.push(root)
  const view = { bucket: { input: 100, output: 50, cacheRead: 300, cacheWrite: 100, calls: 2, cacheSource: 'exact' }, usage: null }
  await React.act(async () => {
    root.render(React.createElement(T.TokenComposition, { t: key => key, view }))
  })
  const bar = container.querySelector('.wm-mix-bar')
  assert.match(bar.getAttribute('aria-label'), /20%/)
  assert.match(bar.getAttribute('aria-label'), /60%/)
  const fills = [...bar.querySelectorAll('.wm-mix-fill')].map(el => el.style.width)
  assert.deepEqual(fills, ['20%', '60%', '20%', '0%'])
  const partialBucket = T.readUsage({ input: 500, prompt: 1000, output: 0, calls: 1, cache_hit_pct: 40 })
  await React.act(async () => {
    root.render(React.createElement(T.TokenComposition, {
      t: key => key === 'unclassifiedPromptTokens' ? 'unclassified prompt' : key,
      view: { bucket: partialBucket, usage: null }
    }))
  })
  const partialBar = container.querySelector('.wm-mix-bar')
  const unknownLegend = [...container.querySelectorAll('.wm-legend-item')]
    .find(item => item.textContent.includes('unclassified prompt'))
  assert.ok(unknownLegend, 'a visible unknown segment has a compact legend label')
  assert.equal(unknownLegend.querySelector('.wm-legend-value').textContent, '100',
    'the residual count renders bare and exact: the label and swatch already qualify it')
  assert.doesNotMatch(unknownLegend.textContent, /[+≈]/,
    'no legacy markers on the unclassified row')
  assert.equal(partialBar.querySelector('[data-part="unknown"]').style.width, '10%')
})

// --- WP13: compact sidebar ------------------------------------------------------
const WP13_LONG_MODEL = 'claude-opus-4-6-thinking-20250601-xlarge-extended-reasoning'

const renderHeader = async (view, presence = 'live', t = key => key) => {
  const container = document.createElement('div')
  document.body.appendChild(container)
  const root = ReactDOMClient.createRoot(container)
  roots.push(root)
  await React.act(async () => {
    root.render(React.createElement(T.MeterHeader, { presence, t, view }))
  })
  return container
}

test('the model label is readable while its exact ID stays in the title', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  T.setRest(async path => sessionFixture(path, { recorded_model: WP13_LONG_MODEL, recorded_provider: null }))
  const container = await renderMeter()
  await flush()
  const model = container.querySelector('.wm-model')
  assert.equal(model.textContent, 'Claude Opus 4.6 Thinking 20250601 XLarge Extended Reasoning')
  assert.equal(model.getAttribute('title'), WP13_LONG_MODEL, 'the tooltip carries the full name')
  assert.ok(container.querySelector('.wm-model-name-row button'), 'the exact ID has a focusable disclosure')
  const badge = container.querySelector('.wm-provider-badge')
  assert.equal(badge, null, 'an unknown provider is not added as sidebar clutter')
})

test('provider-prefixed model IDs have a readable name and keyboard disclosure', async () => {
  const enT = (key, ...args) => {
    const entry = T.I18N.en[key]
    return typeof entry === 'function' ? entry(...args) : entry
  }
  const id = 'deepseek/deepseek-v4.1-flash'
  const container = await renderHeader({ model: id, provider: 'deepseek', fromHistory: true }, 'recorded', enT)
  assert.equal(container.querySelector('.wm-model').textContent, 'DeepSeek V4.1 Flash')
  assert.equal(container.querySelector('.wm-model').title, id)
  assert.equal(container.querySelector('.wm-model-name-row').nextElementSibling.className, 'wm-provider-badge')
  const disclosure = container.querySelector('.wm-model-name-row [aria-label="Exact model ID"]')
  assert.ok(disclosure)
  await React.act(async () => { disclosure.focus() })
  assert.equal(container.querySelector('#wm-info-model-id').textContent, `Exact model ID: ${id}`)
  assert.equal(T.modelDisplayName('deepseek/deepseek-v4.2-flash'), 'DeepSeek V4.2 Flash')
  assert.notEqual(T.modelDisplayName('deepseek/deepseek-v4.1-flash'), T.modelDisplayName('deepseek/deepseek-v4.2-flash'))
  assert.equal(T.modelDisplayName('google/gemma-3-4b-it'), 'Gemma 3 4b It')
  assert.equal(T.modelDisplayName('anthropic/claude-opus-4-6'), 'Claude Opus 4.6')
})

test('a recorded route renders the provider badge with the membership label', async () => {
  resetHost()
  host.state.focusedSessionId.set('runtime-9')
  host.state.focusedStoredSessionId.set('stored-9')
  host.state.model.set('gpt-4o')
  const ledger = T.emptyLedger()
  T.setRest(async path => sessionFixture(path, { recorded_provider: 'anthropic' }))
  ledger.sessions['stored-9'] = histBucket({ provider: 'wrong' })
  T.$ledger.set(ledger)
  const container = await renderMeter()
  await flush()
  const badge = container.querySelector('.wm-provider-badge')
  assert.equal(badge.textContent, 'memProviderAnthropic', 'mapped providers localise')
  assert.equal(badge.getAttribute('title'), 'providerTip')
})

test('an unmapped provider prints its id as-is with the raw-id tooltip', async () => {
  const container = await renderHeader({ model: 'gpt-4o', provider: 'openai', fromHistory: true })
  const badge = container.querySelector('.wm-provider-badge')
  assert.equal(badge.textContent, 'openai')
  assert.equal(badge.getAttribute('title'), 'providerTip')
  const unknown = await renderHeader({ model: 'gpt-4o', provider: null, fromHistory: false })
  const unknownBadge = unknown.querySelector('.wm-provider-badge')
  assert.equal(unknownBadge, null, 'the normal header omits an unknown provider message')
})

test('the provider badge tooltip carries the raw provider id', async () => {
  const enT = (key, ...args) => {
    const entry = T.I18N.en[key]
    return typeof entry === 'function' ? entry(...args) : entry
  }
  const mapped = await renderHeader({ model: 'gpt-4o', provider: 'anthropic', fromHistory: true }, 'recorded', enT)
  const mappedBadge = mapped.querySelector('.wm-provider-badge')
  assert.equal(mappedBadge.textContent, 'Anthropic')
  assert.match(mappedBadge.getAttribute('title'), /anthropic/, 'the mapped badge keeps the raw id in its tooltip')
  const raw = await renderHeader({ model: 'gpt-4o', provider: 'openai', fromHistory: true }, 'recorded', enT)
  const rawBadge = raw.querySelector('.wm-provider-badge')
  assert.equal(rawBadge.textContent, 'openai')
  assert.match(rawBadge.getAttribute('title'), /openai/, 'the unmapped badge keeps the raw id in its tooltip')
})

test('the WP13 labels exist in English and Chinese', () => {
  const { en, zh } = T.I18N
  assert.equal(en.openLedger, 'Open SpendSense')
  assert.equal(zh.openLedger, '打开 SpendSense')
  assert.equal(en.memProviderAnthropic, 'Anthropic')
  assert.equal(zh.memProviderAnthropic, 'Anthropic 服务')
  assert.match(en.providerTip('acme'), /acme/)
  assert.match(zh.providerTip('acme'), /acme/)
  assert.ok(en.providerUnknown.length > 0 && zh.providerUnknown.length > 0)
  assert.ok(en.providerUnknownTip.length > 0 && zh.providerUnknownTip.length > 0)
})

test('the open-ledger button routes to the ledger from the live meter', async () => {
  resetHost()
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  const button = container.querySelector('.wm-meter-sections .wm-open-ledger')
  assert.ok(button, 'the live meter offers the ledger action')
  assert.equal(button.tagName, 'BUTTON', 'a native button stays keyboard-operable')
  assert.equal(button.getAttribute('type'), 'button')
  assert.equal(button.getAttribute('tabindex'), null, 'the button stays in the tab order')
  assert.equal(button.textContent, 'openLedger')
  const seen = []
  const orig = host.navigate
  define('location', dom.window.location)
  define('history', dom.window.history)
  dom.window.location.hash = '#/chat/return-test'
  host.navigate = route => seen.push(route)
  try {
    await React.act(async () => {
      button.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
    })
    await flush(2)
  } finally {
    host.navigate = orig
  }
  assert.deepEqual(seen, ['/spendsense'])
  assert.equal([...container.querySelectorAll('button')].some(el => el.textContent === 'readBenefitUsageLink'), false,
    'the pane has no redundant Usage link')
  host.navigate = orig
  delete globalThis.location
  delete globalThis.history
})

test('the empty state offers the ledger action', async () => {
  resetHost()
  T.setRest(async path => sessionFixture(path, { totals: { calls: 0 } }))
  host.state.focusedSessionId.set('brand-new')
  const container = await renderMeter()
  await flush()
  const button = container.querySelector('.wm-meter-empty .wm-open-ledger')
  assert.ok(button, 'the empty state offers the ledger action')
  assert.equal(button.tagName, 'BUTTON', 'a native button stays keyboard-operable')
  const seen = []
  const orig = host.navigate
  host.navigate = route => seen.push(route)
  try {
    await React.act(async () => {
      button.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
    })
    await flush(2)
  } finally {
    host.navigate = orig
  }
  assert.deepEqual(seen, ['/spendsense'])
})

test('the meter stylesheet pins the compact container rules', () => {
  assert.match(T.METER_CSS, /container-type:\s*inline-size/, 'the pane is a container')
  assert.match(T.METER_CSS, /@container[^{]*max-width:\s*320px/, 'the 320px compact query exists')
  assert.match(T.METER_CSS, /wm-gauge-stat\[data-kind="saved"\]/, 'the savings value has its own responsive row')
  assert.match(T.METER_CSS, /--wm-gauge-ring:68px/, 'the narrow gauge keeps the larger legible ring')
  assert.match(T.METER_CSS, /\.wm-open-ledger/, 'the ledger button is styled')
})

test('the default pane carries no certainty pills; provenance stays in the info controls', async () => {
  resetHost()
  host.state.focusedSessionId.set('rule62-session')
  host.state.focusedStoredSessionId.set('rule62-conversation')
  const ledger = T.emptyLedger()
  ledger.sessions['rule62-conversation'] = histBucket({
    input: 400000, output: 50000, cacheRead: 600000, cacheWrite: 0, calls: 10,
    pricedTokens: 1050000, cost: 1.5, sources: { bundled: 1050000 },
  })
  T.$ledger.set(ledger)
  host.state.focusedUsage.set(liveUsage())
  const container = await renderMeter()
  await flush()
  assert.equal(container.querySelectorAll('[data-certainty]').length, 0,
    'rule 62: no Partial/Unknown pill in the default pane')
  for (const figure of container.querySelectorAll('.wm-kpi-figure, .wm-metric-value, .wm-legend-value, .wm-ring-text')) {
    assert.doesNotMatch(figure.textContent, /[+≈]/, `rule 62: bare figure (${figure.textContent})`)
  }
  assert.match(await openTip(container, 'cost-source'), /sessionEvidenceNote/)
})

test('a resumed conversation restores Session scope through the stored session id', async () => {
  resetHost()
  const requests = []
  const originalRest = T.getRest()
  const summaryFor = sid => ({
    ok: true, session_id: sid,
    population: { requested: 'all', satisfied: true, separable: false },
    totals: { calls: 11, input_tokens: 90000, output_tokens: 20000, prompt_tokens: 737200,
      cache_read_tokens: 467900, cache_write_tokens: 0,
      cache_read_state: 'reported', cache_write_state: 'unknown', unpriced_tokens: 0 },
    valuation: { api_equivalent_usd: .5, api_equivalent_basis: 'exact',
      read_benefit_usd: 1.149055, read_benefit_basis: 'exact',
      read_benefit_calls: 9, read_benefit_tokens: 467900,
      savings_usd: 0, savings_basis: 'indeterminate', coverage: null,
      covered_calls: 0, excluded_calls: 11, cache_hit_rate: .63, cache_hit_rate_basis: 'all_calls' },
  })
  T.setRest(async path => {
    requests.push(path)
    if (path.startsWith('/session/summary?')) {
      const sid = new URL(path, 'http://test').searchParams.get('session_id')
      if (sid === 'runtime-new') {
        return { ok: true, session_id: sid,
          population: { requested: 'all', satisfied: true, separable: false },
          totals: { calls: 0, input_tokens: 0, output_tokens: 0, prompt_tokens: 0,
            cache_read_tokens: 0, cache_write_tokens: 0,
            cache_read_state: 'reported', cache_write_state: 'reported' },
          valuation: { savings_basis: 'indeterminate', covered_calls: 0, excluded_calls: 0 } }
      }
      if (sid === 'stored-durable') return summaryFor(sid)
    }
    return { rate: null }
  })
  host.state.focusedSessionId.set('runtime-new')
  host.state.focusedStoredSessionId.set('stored-durable')
  host.state.model.set('gpt-4o')
  queryClient.setQueryData(T.catalogQuery('runtime-new', 'gpt-4o', false).queryKey,
    { model: 'gpt-4o', provider: 'openai' })
  const container = await renderMeter()
  await flush()
  try {
    assert.ok(requests.some(path => path.includes('session_id=stored-durable')),
      `the stored id is tried exactly: ${requests}`)
    assert.ok(!requests.some(path => path.includes('session_id=runtime-new')),
      `the winning first leg short-circuits: ${requests}`)
    assert.equal(container.querySelector('.wm-scope-chip').textContent, 'scopeSession',
      'the durable identity restores Session scope after a resume')
    assert.equal(container.querySelector('[data-kind="saved"] .wm-metric-value').textContent, '$1.15',
      'the session read benefit returns with the restored scope')
  } finally {
    T.restoreRest(originalRest)
  }
})

test('a runtime-keyed session restores Session scope through the runtime fallback leg', async () => {
  resetHost()
  const requests = []
  const originalRest = T.getRest()
  T.setRest(async path => {
    requests.push(path)
    if (path.startsWith('/session/summary?')) {
      const sid = new URL(path, 'http://test').searchParams.get('session_id')
      if (sid === 'stored-empty') {
        return { ok: true, session_id: sid,
          population: { requested: 'all', satisfied: true, separable: false },
          totals: { calls: 0, input_tokens: 0, output_tokens: 0, prompt_tokens: 0,
            cache_read_tokens: 0, cache_write_tokens: 0,
            cache_read_state: 'reported', cache_write_state: 'reported' },
          valuation: { savings_basis: 'indeterminate', covered_calls: 0, excluded_calls: 0 } }
      }
      if (sid === 'runtime-live') {
        return { ok: true, session_id: sid,
          population: { requested: 'all', satisfied: true, separable: false },
          totals: { calls: 2, input_tokens: 100, output_tokens: 10, prompt_tokens: 200,
            cache_read_tokens: 100, cache_write_tokens: 0,
            cache_read_state: 'reported', cache_write_state: 'reported', unpriced_tokens: 0 },
          valuation: { api_equivalent_usd: .001, api_equivalent_basis: 'exact',
            read_benefit_usd: .005, read_benefit_basis: 'exact',
            read_benefit_calls: 2, read_benefit_tokens: 100,
            savings_usd: 0, savings_basis: 'exact', coverage: 1,
            covered_calls: 2, excluded_calls: 0, cache_hit_rate: 0, cache_hit_rate_basis: 'all_calls' } }
      }
    }
    return { rate: null }
  })
  host.state.focusedSessionId.set('runtime-live')
  host.state.focusedStoredSessionId.set('stored-empty')
  host.state.model.set('gpt-4o')
  queryClient.setQueryData(T.catalogQuery('runtime-live', 'gpt-4o', false).queryKey,
    { model: 'gpt-4o', provider: 'openai' })
  const container = await renderMeter()
  await flush()
  try {
    const tried = requests.filter(path => path.startsWith('/session/summary?'))
      .map(path => new URL(path, 'http://test').searchParams.get('session_id'))
    assert.deepEqual(tried, ['stored-empty', 'runtime-live'],
      'the empty stored leg falls through to the runtime id in order')
    assert.equal(container.querySelector('.wm-scope-chip').textContent, 'scopeSession',
      'the runtime fallback restores Session scope with exact evidence')
    assert.equal(container.querySelector('[data-kind="saved"] .wm-metric-value').textContent, '$0.0050',
      'the runtime benefit renders bare with no qualifier')
  } finally {
    T.restoreRest(originalRest)
  }
})

test('a non-empty but invalid first leg never blocks a valid alternative identity', async () => {
  resetHost()
  const requests = []
  const originalRest = T.getRest()
  T.setRest(async path => {
    requests.push(path)
    if (path.startsWith('/session/summary?')) {
      const sid = new URL(path, 'http://test').searchParams.get('session_id')
      if (sid === 'stored-poisoned') {
        return { ok: true, session_id: sid,
          population: { requested: 'main', satisfied: false, separable: false },
          totals: { calls: 5, input_tokens: 100, output_tokens: 10, prompt_tokens: 200,
            cache_read_tokens: 100, cache_write_tokens: 0,
            cache_read_state: 'reported', cache_write_state: 'reported' },
          valuation: { api_equivalent_usd: .001, api_equivalent_basis: 'exact',
            read_benefit_usd: .005, read_benefit_basis: 'exact',
            read_benefit_calls: 5, read_benefit_tokens: 100,
            savings_usd: 0, savings_basis: 'exact', coverage: 1,
            covered_calls: 5, excluded_calls: 0, cache_hit_rate: 0, cache_hit_rate_basis: 'all_calls' } }
      }
      if (sid === 'runtime-clean') {
        return { ok: true, session_id: sid,
          population: { requested: 'all', satisfied: true, separable: false },
          totals: { calls: 2, input_tokens: 100, output_tokens: 10, prompt_tokens: 200,
            cache_read_tokens: 100, cache_write_tokens: 0,
            cache_read_state: 'reported', cache_write_state: 'reported', unpriced_tokens: 0 },
          valuation: { api_equivalent_usd: .001, api_equivalent_basis: 'exact',
            read_benefit_usd: .005, read_benefit_basis: 'exact',
            read_benefit_calls: 2, read_benefit_tokens: 100,
            savings_usd: 0, savings_basis: 'exact', coverage: 1,
            covered_calls: 2, excluded_calls: 0, cache_hit_rate: 0, cache_hit_rate_basis: 'all_calls' } }
      }
    }
    return { rate: null }
  })
  host.state.focusedSessionId.set('runtime-clean')
  host.state.focusedStoredSessionId.set('stored-poisoned')
  host.state.model.set('gpt-4o')
  queryClient.setQueryData(T.catalogQuery('runtime-clean', 'gpt-4o', false).queryKey,
    { model: 'gpt-4o', provider: 'openai' })
  const container = await renderMeter()
  await flush()
  try {
    const tried = requests.filter(path => path.startsWith('/session/summary?'))
      .map(path => new URL(path, 'http://test').searchParams.get('session_id'))
    assert.deepEqual(tried, ['stored-poisoned', 'runtime-clean'],
      'the rejected stored leg precedes the runtime fallback')
    assert.equal(container.querySelector('.wm-scope-chip').textContent, 'scopeSession',
      'the valid runtime leg wins over the non-empty invalid stored leg')
    assert.equal(container.querySelector('[data-kind="saved"] .wm-metric-value').textContent, '$0.0050',
      'the valid leg restores the session read benefit')
  } finally {
    T.restoreRest(originalRest)
  }
})

test('a brand-new conversation queries only the runtime session id', async () => {
  resetHost()
  const requests = []
  const originalRest = T.getRest()
  T.setRest(async path => {
    requests.push(path)
    if (path.startsWith('/session/summary?')) {
      return { ok: true, session_id: 'runtime-only',
        population: { requested: 'all', satisfied: true, separable: false },
        totals: { calls: 0, input_tokens: 0, output_tokens: 0, prompt_tokens: 0,
          cache_read_tokens: 0, cache_write_tokens: 0,
          cache_read_state: 'reported', cache_write_state: 'reported' },
        valuation: { savings_basis: 'indeterminate', covered_calls: 0, excluded_calls: 0 } }
    }
    return { rate: null }
  })
  host.state.focusedSessionId.set('runtime-only')
  host.state.focusedStoredSessionId.set(null)
  const container = await renderMeter()
  await flush()
  try {
    const summaryPaths = requests.filter(path => path.startsWith('/session/summary?'))
    assert.equal(summaryPaths.length, 1, `one exact request: ${summaryPaths}`)
    assert.ok(summaryPaths[0].includes('session_id=runtime-only'))
    assert.doesNotMatch(container.textContent, /scopeSession/,
      'an empty session keeps the honest fallback scope')
  } finally {
    T.restoreRest(originalRest)
  }
})

test('a backend error does not trigger a second-leg session request', async () => {
  resetHost()
  const requests = []
  const originalRest = T.getRest()
  const previousTranslate = i18nBackend.t
  i18nBackend.t = (key, ...args) => {
    const value = T.I18N.en[key]
    return typeof value === 'function' ? value(...args) : value ?? key
  }
  T.setRest(async path => {
    requests.push(path)
    if (path.startsWith('/session/summary?')) throw new Error('boom-unreachable')
    return { rate: null }
  })
  host.state.focusedSessionId.set('runtime-err')
  host.state.focusedStoredSessionId.set('stored-err')
  const ledger = T.emptyLedger()
  ledger.sessions['stored-err'] = histBucket({ cost: 1.5 })
  T.$ledger.set(ledger)
  const container = await renderMeter()
  await flush()
  try {
    assert.equal(requests.filter(path => path.startsWith('/session/summary?')).length, 1,
      `transport errors fail fast: ${requests}`)
    assert.ok(container.querySelector('.wm-meter-empty'))
    assert.doesNotMatch(container.textContent, /boom-unreachable|1.50/)
  } finally {
    T.restoreRest(originalRest)
    i18nBackend.t = previousTranslate
  }
})

test('a provider-native effective rate leads the Rates panel with the original comparison', async () => {
  resetHost()
  const originalRest = T.getRest()
  const previousTranslate = i18nBackend.t
  i18nBackend.t = (key, ...args) => {
    const value = T.I18N.en[key]
    return typeof value === 'function' ? value(...args) : value ?? key
  }
  T.setRest(async path => {
    if (path.startsWith('/session/summary?')) return sessionFixture(path, { recorded_provider: 'nous', recorded_model: 'deepseek/deepseek-v4.1-flash-test' })
    if (path.startsWith('/rates?')) return {
      ok: true,
      catalogue: { as_of: '2026-11-25T00:00:00Z', stale: false },
      rate: { provider: 'nous', model: 'deepseek/deepseek-v4.1-flash-test', route_provider: 'nous',
        input: null, output: null, cache_read: null, cache_write: null,
        cache_write_rates: [], has_tiers: false, flat: true, tiers: [],
        tier_semantics: null, provenance: 'unpriced', source: '', provisional: [] },
      effective_rate: { input: 0.03, output: 0.12, cache_read: 0.0006, cache_write: 0.2, basis: 'effective',
        list_input: 0.15, list_output: 0.6, list_cache_read: 0.003,
        as_of: '2026-11-25T21:33:20Z' }
    }
    return { rate: null }
  })
  host.state.model.set('deepseek/deepseek-v4.1-flash-test')
  queryClient.setQueryData(T.catalogQuery('s1', 'deepseek/deepseek-v4.1-flash-test', false).queryKey,
    { model: 'deepseek/deepseek-v4.1-flash-test', provider: 'nous' })
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage({ model: 'deepseek/deepseek-v4.1-flash-test' }))
  const container = await renderMeter()
  await flush(3)
  try {
    const toggle = container.querySelector('.wm-rates-toggle')
    assert.ok(toggle, 'the Rates panel renders')
    assert.match(toggle.textContent, /Billed rates/,
      'the label names the billed basis when the provider publishes rates')
    await React.act(async () => {
      toggle.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
    })
    await flush(2)
    const body = container.querySelector('#wm-rates-body')
    assert.ok(body, 'the Rates panel opens')
    const cells = Object.fromEntries(
      [...body.querySelectorAll('.wm-rate-cell')].map(cell => [
        cell.querySelector('.wm-metric-label').textContent,
        cell.querySelector('.wm-metric-value').textContent]))
    assert.equal(cells['Input'], '$0.03', `billed input rate leads: ${JSON.stringify(cells)}`)
    assert.equal(cells['Output'], '$0.12', `billed output rate leads: ${JSON.stringify(cells)}`)
    assert.equal(cells['Cache read'], '$0.0006', `billed cache rate leads: ${JSON.stringify(cells)}`)
    assert.equal(cells['Cache write'], '$0.2')
    assert.equal(cells['Original (list)'], '$0.15 / $0.6 / $0.003',
      `the undiscounted comparison renders once: ${JSON.stringify(cells)}`)
  } finally {
    T.restoreRest(originalRest)
    i18nBackend.t = previousTranslate
  }
})

test('without a native rate the catalogue card keeps its label and basis', async () => {
  resetHost()
  const originalRest = T.getRest()
  const previousTranslate = i18nBackend.t
  i18nBackend.t = (key, ...args) => {
    const value = T.I18N.en[key]
    return typeof value === 'function' ? value(...args) : value ?? key
  }
  T.setRest(async path => {
    if (path.startsWith('/session/summary?')) return sessionFixture(path)
    if (path.startsWith('/rates?')) return {
      ok: true,
      catalogue: { as_of: '2026-11-25T00:00:00Z', stale: false },
      rate: { provider: 'openai', model: 'gpt-4o', route_provider: 'openai',
        input: 2.5, output: 10.0, cache_read: 1.25, cache_write: null,
        cache_write_rates: [], has_tiers: false, flat: true, tiers: [],
        tier_semantics: null, provenance: 'models_dev_route', source: '',
        provisional: [] }
    }
    return { rate: null }
  })
  host.state.model.set('gpt-4o')
  queryClient.setQueryData(T.catalogQuery('s1', 'gpt-4o', false).queryKey,
    { model: 'gpt-4o', provider: 'openai' })
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage({ model: 'gpt-4o' }))
  const container = await renderMeter()
  await flush()
  try {
    const toggle = container.querySelector('.wm-rates-toggle')
    assert.match(toggle.textContent, /Rates \(\$\/Mtok\)/,
      'the catalogue card keeps its unqualified label when it is the basis')
    await React.act(async () => {
      toggle.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
    })
    await flush(2)
    const body = container.querySelector('#wm-rates-body')
    const labels = [...body.querySelectorAll('.wm-rate-cell .wm-metric-label')]
      .map(el => el.textContent)
    assert.deepEqual(labels, ['Input', 'Output', 'Cache read'],
      'no original line on a catalogue-basis card')
  } finally {
    T.restoreRest(originalRest)
    i18nBackend.t = previousTranslate
  }
})

test('billed-only rates do not invent an original list price', async () => {
  // The rates disclosure must never supply its own session valuation.
  resetHost()
  const originalRest = T.getRest()
  const previousTranslate = i18nBackend.t
  i18nBackend.t = (key, ...args) => {
    const value = T.I18N.en[key]
    return typeof value === 'function' ? value(...args) : value ?? key
  }
  T.setRest(async path => {
    if (path.startsWith('/session/summary?')) return sessionFixture(path, { recorded_provider: 'nous', recorded_model: 'deepseek/deepseek-v4.1-flash-only' })
    if (path.startsWith('/rates?')) return {
      ok: true,
      catalogue: { as_of: '2026-11-25T00:00:00Z', stale: false },
      rate: null,
      effective_rate: { input: 0.03, output: 0.12, cache_read: 0.0006, basis: 'effective',
        list_input: null, list_output: null, list_cache_read: null,
        as_of: '2026-11-25T21:33:20Z' }
    }
    return { rate: null }
  })
  // No catalog payload pricing: the bundled card supplies the list basis.
  host.state.model.set('deepseek/deepseek-v4.1-flash-only')
  queryClient.setQueryData(T.catalogQuery('s1', 'deepseek/deepseek-v4.1-flash-only', false).queryKey,
    { model: 'deepseek/deepseek-v4.1-flash-only', provider: 'nous' })
  host.state.focusedSessionId.set('s1')
  host.state.focusedUsage.set(liveUsage({ model: 'deepseek/deepseek-v4.1-flash-only' }))
  const container = await renderMeter()
  await flush(3)
  try {
    const toggle = container.querySelector('.wm-rates-toggle')
    assert.match(toggle.textContent, /Billed rates/,
      'the billed panel still leads on an effective-only response')
    await React.act(async () => {
      toggle.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
    })
    await flush(2)
    const body = container.querySelector('#wm-rates-body')
    assert.ok(body)
    const cells = [...body.querySelectorAll('.wm-rate-cell .wm-metric-label')]
      .map(el => el.textContent)
    assert.ok(!cells.includes('Original (list)'), 'no original line when the native row lacks one')
    // The session amount comes from the summary independently of the rate panel.
    const figure = container.querySelector('.wm-kpi-figure')
    assert.ok(figure && figure.textContent !== '—' && figure.textContent !== '',
      `session keeps its estimate: ${figure?.textContent}`)
  } finally {
    T.restoreRest(originalRest)
    i18nBackend.t = previousTranslate
  }
})

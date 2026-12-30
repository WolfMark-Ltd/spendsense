// Run: node --test --test-force-exit test/*.test.mjs
//
// Presentation regressions for the Token & Cost pane (0.2.4-ui-1):
// a missing `src_backend` translation rendered the raw key beside the price, the
// totals heading said "This session" while showing a conversation bucket, and the
// ≈ marker was applied to the exact input counter while the derived cache rows
// carried no `derived` tag at all.
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { pathToFileURL } from 'node:url'

const src = readFileSync(new URL('../desktop/plugin.js', import.meta.url), 'utf8')
const stub = `
const atom = v => { let s = v; return { get: () => s, set: n => { s = n }, listen: () => () => {} } }
const gatewayActivationEpoch = () => 1
const computed = (stores, cb) => {
  const list = Array.isArray(stores) ? stores : [stores]
  return { get: () => cb(...list.map(s => s.get())), listen: () => () => {} }
}
const noop = () => null
const Badge = noop, Button = noop, Codicon = noop, SegmentedControl = noop, Tip = noop
const cn = (...a) => a.filter(Boolean).join(' ')
const host = { state: { focusedSessionId: { get: () => null, listen: () => () => {} }, focusedStoredSessionId: { get: () => null, listen: () => () => {} }, profile: { get: () => '' }, focusedSessionProfile: { get: () => '' } }, notify() {}, navigate() {}, request: async () => null }
const useEffect = noop
const useRef = initial => ({ current: initial })
const queryClient = { fetchQuery: async q => q.queryFn(), getQueryData: () => null }
const usePluginI18n = noop, useQuery = noop, useValue = noop
const jsx = noop, jsxs = noop
`
const body = src
  .replace(/import \{[^}]*\} from '@hermes\/plugin-sdk'\n/, stub)
  .replace(/import \{[^}]*\} from 'react'\n/, '')
  .replace(/import \{ jsx, jsxs \} from 'react\/jsx-runtime'\n/, '')
globalThis.window = { location: { hash: '' }, addEventListener() {}, removeEventListener() {} }
const dir = mkdtempSync(join(process.env.TMPDIR || tmpdir(), 'tcm-ui-'))
const file = join(dir, 'plugin.mjs')
writeFileSync(file, body)
const T = (await import(pathToFileURL(file).href)).__test

/** The host returns the key itself when a translation is missing. */
const rawT = (key, ...args) => {
  const entry = T.I18N.en[key]
  if (typeof entry === 'function') return entry(...args)
  return entry == null ? key : entry
}
const en = T.I18N.en
const zh = T.I18N.zh

const bucket = (over = {}) => ({
  input: 328_500, output: 57_100, cacheRead: 1_000_000, cacheWrite: 0,
  calls: 57, pricedTokens: 6_255_600, unpricedTokens: 0, cacheEstimated: true,
  cacheReadEvidence: 'estimated', cacheWriteEvidence: 'unknown', ...over
})

test('cache coverage lines follow the chosen language', () => {
  const translator = language => (key, ...args) => {
    const entry = T.I18N[language][key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  const data = { input: 100, cacheRead: 100, cacheWrite: 0,
    cacheExactPrompt: 100, cacheEstimatedPrompt: 50 }
  assert.equal(T.cacheCoverageLine(translator('en'), .75, data),
    '75% of prompt tokens covered · 50% exact · 25% estimated')
  assert.equal(T.cacheCoverageLine(translator('zh'), .75, data),
    '提示词令牌覆盖率 75% · 精确 50% · 估算 25%')
  assert.equal(T.cacheCoverageLine(translator('en'), null, data), '',
    'unavailable coverage is omitted, not shown as 0%')
  assert.equal(T.cacheCoverageLine(translator('zh'), undefined, data), '')
  assert.equal(translator('zh')('cacheCoverageRange', 75), '缓存数据覆盖提示词令牌的 75%')
  for (const language of ['en', 'zh']) {
    for (const key of ['cacheCoverageUnavailable', 'cacheCoverageBasis', 'weightedCacheHit']) {
      assert.notEqual(translator(language)(key), key, `${language} has ${key}`)
    }
  }
})

test('Coverage help uses the same session denominator in both locales', () => {
  assert.match(en.cacheCoverageHelp(en.meterCoverageScope), /cache reads ÷ all recorded prompt tokens for this session/)
  assert.match(zh.cacheCoverageHelp(zh.meterCoverageScope), /当前会话的缓存读取令牌 ÷ 全部已记录提示词令牌/)
  assert.equal(en.coverageHelpLabel, 'Coverage details')
  assert.equal(zh.coverageHelpLabel, '覆盖率说明')
})

test('every pricing-source fallback has a human label, never the raw key', () => {
  for (const origin of Object.keys(T.SOURCE_FALLBACKS)) {
    const label = T.sourceLabel(rawT, origin, null, false)
    assert.ok(label && !label.startsWith('src_'), `${origin} -> ${label}`)
    assert.notEqual(label, `src_${origin}`)
    // The English dictionary must own the string so it can be translated.
    assert.ok(en[`src_${origin}`], `missing en key src_${origin}`)
  }
})

test('backend rates read as an estimate, not a provider charge', () => {
  const label = T.sourceLabel(rawT, 'backend', null, false)
  assert.equal(label, 'Hermes backend estimate')
  assert.doesNotMatch(label, /reported|billed|invoice|charged/i)
  assert.equal(zh.src_backend, 'WolfMark 后端估算')
})

test('an unknown future origin is humanised rather than printed', () => {
  assert.equal(T.sourceFallback('route_card'), 'route card (estimate)')
  assert.equal(T.sourceLabel(rawT, 'route_card', null, false), 'route card (estimate)')
  assert.doesNotMatch(T.sourceLabel(rawT, 'route_card', null, false), /src_/)
})

test('a missing translation falls back to the human label, not the key', () => {
  const emptyT = key => key
  assert.equal(T.sourceLabel(emptyT, 'gateway', null, false), 'gateway-reported')
  assert.equal(T.sourceLabel(emptyT, 'backend', null, false), 'Hermes backend estimate')
  // Borrowed-rate warnings still go through the dictionary's function entries.
  assert.match(T.sourceLabel(rawT, 'foreign', 'zai', false), /borrowed from zai/)
})

test('the totals heading follows the bucket scope', () => {
  assert.equal(T.scopeTotalsTitle(rawT, true), 'Conversation totals')
  assert.equal(T.scopeTotalsTitle(rawT, false), 'This run’s totals')
  assert.equal(zh.scopeTotalsConversation, '对话总计')
  // "This session" must no longer label an all-runs conversation bucket.
  const b = bucket()
  const rows = T.tokenRows(rawT, b, false, null)
  assert.ok(rows.every(r => r.label !== 'This session'))
})

test('estimated reads stay visible with a partial flag and unknown writes stay missing', () => {
  const rows = T.tokenRows(rawT, bucket(), false, null)
  const byKey = Object.fromEntries(rows.map(r => [r.key, r]))
  assert.equal(byKey.i.value, '328.5k', 'exact input counter stays bare')
  assert.ok(!byKey.i.partial)
  assert.equal(byKey.cr.value, '1.00M', 'a measured estimate shows bare')
  assert.equal(byKey.cr.partial, true, 'imperfect evidence rides a partial flag, not an ≈ prefix')
  assert.equal(byKey.cr.label, 'Cache read', 'the figure carries no second caveat')
  assert.equal(byKey.cw.value, '—', 'an unknown-evidence counter is missing, never a measured zero')
  assert.ok(!byKey.cw.partial, 'a missing counter needs no partial flag')
  assert.equal(byKey.cu, undefined, 'nothing hidden, nothing unclassified')
  assert.equal(byKey.tt.label, 'Total', 'the total label stays short')
  assert.equal(byKey.tt.value, '1.39M', 'the total shows bare')
  assert.equal(byKey.tt.partial, true, 'the total flags an estimated cache component')
  assert.doesNotMatch(byKey.c.label, /≈/)
})

test('exact provider cache fields are shown without an estimate marker', () => {
  const rows = T.tokenRows(rawT, bucket({ cacheEstimated: false,
    cacheReadEvidence: 'reported', cacheWriteEvidence: 'reported' }), false, null)
  const byKey = Object.fromEntries(rows.map(r => [r.key, r]))
  assert.ok(rows.every(r => !r.value.includes('≈')))
  assert.ok(rows.every(r => !r.partial), 'reported evidence needs no partial flags')
  assert.equal(byKey.cr.value, '1.00M', 'a reported read shows bare')
  assert.equal(byKey.cw.value, '0', 'a reported zero is a measured zero, distinct from missing')
  assert.doesNotMatch(byKey.cr.label, /derived/)
  assert.doesNotMatch(byKey.tt.label, /derived/)
})

test('an unattributed cache counter stays a dash and its tokens stay unclassified', () => {
  const rows = T.tokenRows(rawT, bucket({ cacheRead: 50_000, cacheWrite: 179_400,
    cacheReadEvidence: 'reported', cacheWriteEvidence: 'unknown' }), false, null)
  const byKey = Object.fromEntries(rows.map(r => [r.key, r]))
  assert.equal(byKey.cw.value, '—', 'unknown evidence cannot figure as a measurement')
  assert.ok(!byKey.cw.partial)
  assert.equal(byKey.cr.value, '50.0k', 'the reported stream is unaffected')
  assert.ok(!byKey.cr.partial)
  const unclassified = rows.find(r => r.key === 'cu')
  assert.equal(unclassified.value, T.fmtTokens(179_400), 'unattributed tokens stay visible, bare')
  assert.equal(byKey.tt.value, '615.0k', 'the total still accounts every counter')
  assert.equal(byKey.tt.partial, true, 'hidden streams flag the total')
})

test('a tracked derived write portion stays unclassified inside a partial mix', () => {
  const rows = T.tokenRows(rawT, bucket({ input: 0, output: 0, cacheRead: 0, cacheWrite: 110,
    cacheReadEvidence: 'reported', cacheWriteEvidence: 'partial', derivedCacheWrite: 100,
    cacheEstimated: false }), false, null)
  const byKey = Object.fromEntries(rows.map(r => [r.key, r]))
  assert.equal(byKey.cw.value, '10', 'only the measured portion figures as usage')
  assert.equal(byKey.cw.partial, true, 'the mix keeps its partial flag')
  assert.equal(byKey.cr.value, '0', 'a reported zero beside the mix stays a measured zero')
  const unclassified = rows.find(r => r.key === 'cu')
  assert.equal(unclassified.value, '100', 'the reconstructed portion stays visible, not measured')
})

test('a partial mix with an unknown portion stays unclassified, never measured', () => {
  const rows = T.tokenRows(rawT, bucket({ input: 0, output: 0, cacheRead: 0, cacheWrite: 110,
    cacheReadEvidence: 'reported', cacheWriteEvidence: 'partial', cacheEstimated: false }), false, null)
  const byKey = Object.fromEntries(rows.map(r => [r.key, r]))
  assert.equal(byKey.cw.value, '—', 'an inseparable mix cannot figure as usage')
  assert.ok(!byKey.cw.partial, 'a missing measurement takes no chip')
  assert.equal(rows.find(r => r.key === 'cu').value, '110',
    'the inseparable tokens stay visible, not measured')
})

test('a reported stream needs no tracked portion to figure as usage', () => {
  const rows = T.tokenRows(rawT, bucket({ input: 0, output: 0, cacheRead: 0, cacheWrite: 50,
    cacheReadEvidence: 'reported', cacheWriteEvidence: 'reported', cacheEstimated: false }), false, null)
  const byKey = Object.fromEntries(rows.map(r => [r.key, r]))
  assert.equal(byKey.cw.value, '50', 'reported evidence means every write was measured')
  assert.ok(!byKey.cw.partial)
  assert.equal(rows.find(r => r.key === 'cu'), undefined, 'nothing is hidden, so nothing is unclassified')
})

test('rows and composition agree on unknown, null and zero derived portions', () => {
  const cases = [
    // [label, marker value (undefined = absent key), evidence, row value, unclassified]
    ['absent marker, partial', undefined, 'partial', '—', 110],
    ['explicit null marker, partial', null, 'partial', '—', 110],
    ['absent marker, estimated', undefined, 'estimated', '—', 110],
    ['explicit null marker, estimated', null, 'estimated', '—', 110],
    ['zero marker, partial', 0, 'partial', '110', 0],
  ]
  for (const [label, marker, evidence, rowValue, unclassified] of cases) {
    const over = { input: 0, output: 0, cacheRead: 0, cacheWrite: 110,
      cacheReadEvidence: 'reported', cacheWriteEvidence: evidence, cacheEstimated: false }
    if (marker !== undefined) over.derivedCacheWrite = marker
    const b = bucket(over)
    const rows = T.tokenRows(rawT, b, false, null)
    const byKey = Object.fromEntries(rows.map(r => [r.key, r]))
    assert.equal(byKey.cw.value, rowValue, `${label}: the row keeps the rule`)
    const cu = rows.find(r => r.key === 'cu')
    assert.equal(cu?.value ?? 'none', unclassified ? T.fmtTokens(unclassified) : 'none',
      `${label}: the residual stays visible in the rows`)
    if (!unclassified) {
      assert.equal(byKey.cw.partial, true, `${label}: the measured subtotal keeps its chip`)
    }
    const shares = T.compositionShares(b)
    assert.equal(shares.write, unclassified ? 0 : 110, `${label}: the bar mirrors the rows`)
    assert.equal(shares.unknown, unclassified, `${label}: the unknown slice mirrors the rows`)
  }
})

test('a reconstructed cache write never reads as confirmed usage', () => {
  const rows = T.tokenRows(rawT, bucket({ cacheRead: 0, cacheWrite: 216_795,
    cacheReadEvidence: 'unknown', cacheWriteEvidence: 'derived' }), false, null)
  const cw = rows.find(r => r.key === 'cw')
  assert.equal(cw.value, '—')
  assert.equal(cw.label, 'Cache write')
  const unclassified = rows.find(row => row.key === 'cu')
  assert.equal(unclassified.label, rawT('unclassifiedPromptTokens'))
  assert.equal(unclassified.value, T.fmtTokens(216_795),
    'a derived write stays visible in the unclassified segment, bare: the label already qualifies it')
})

test('context is shown only when the gateway supplies it', () => {
  const withCtx = T.tokenRows(rawT, bucket(), true, { context_percent: 42, context_used: 84_000, context_max: 200_000 })
  assert.equal(withCtx.find(r => r.key === 'ctx').value, '42% · 84.0k/200.0k')
  assert.equal(T.tokenRows(rawT, bucket(), false, null).find(r => r.key === 'ctx'), undefined)
})

test('the rates note explains the differing estimate without claiming a charge', () => {
  assert.match(en.ratesNote, /not the provider’s invoice/i)
  assert.match(en.ratesNote, /peak|off-peak/i)
  assert.match(en.ratesNote, /different estimate/i)
  assert.ok(zh.ratesNote && !zh.ratesNote.startsWith('ratesNote'))
  assert.match(en.ratesCurrentNote, /current rates/i)
  assert.ok(zh.ratesCurrentNote && !zh.ratesCurrentNote.startsWith('ratesCurrentNote'))
  assert.match(en.settingsAutoRefreshToggle, /session meter always reads the backend session summary/i)
  assert.match(zh.settingsAutoRefreshToggle, /会话计量器始终读取后端会话汇总/)
  assert.ok(en.readBenefitMixedExplanation
    && !en.readBenefitMixedExplanation.startsWith('readBenefitMixedExplanation'))
  assert.ok(zh.readBenefitMixedExplanation
    && !zh.readBenefitMixedExplanation.startsWith('readBenefitMixedExplanation'))
  assert.ok(!zh.readBenefitBilledExplanation.includes('当前会话'))
})

const RATES = { input: 0.15, output: 0.6, cache: 0.003, inputKnown: true, outputKnown: true, cacheKnown: true }

test('cache savings reconcile with the displayed rate card', () => {
  // Synthetic token counts keep the savings calculation reproducible.
  const live = T.liveSavings({ cacheRead: 1_000_000 }, RATES)
  const turn = T.liveSavings({ cacheRead: 2_000_000 }, RATES)
  assert.ok(Math.abs(live - 0.147) < 1e-6, String(live))
  assert.ok(Math.abs(turn - 0.294) < 1e-6, String(turn))
  for (const [read, value] of [[1_000_000, live], [2_000_000, turn]]) {
    assert.equal(value, (read * (RATES.input - RATES.cache)) / 1e6)
  }
})

test('savings ignore a stored value accumulated at other rates', () => {
  // hist.saved is recorded at whatever card applied then; beside a different
  // current card it would contradict the rates shown under it.
  const bucket = { cacheRead: 1_000_000, saved: 0.094 }
  assert.ok(Math.abs(T.liveSavings(bucket, RATES) - 0.147) < 1e-6)
  assert.equal(T.liveSavings(bucket, null), null)
  assert.equal(T.liveSavings(null, RATES), null)
})

test('savings are labelled as theoretical, not cash', () => {
  assert.match(en.cacheTitle, /cache/i)
  assert.equal(en.savedGauge, 'Theoretical net savings')
  // The wording must not imply a provider credit or recorded billing.
  assert.doesNotMatch(en.savedGauge, /refund|credit|billed|cash/i)
  // The compact gauge label leans on its tooltip for the methodology.
  assert.match(en.savingsInfo, /theoretical/i)
  assert.match(en.savingsInfo, /api-equivalent/i)
  assert.match(en.savingsInfo, /not a provider charge or subscription saving/i)
  assert.match(en.savingsInfo, /route or peak rates may differ/i)
  assert.match(en.savingsInfo, /cache writes may cost more or less/i)
  assert.match(en.savingsInfo, /published premiums and retention options are included/i)
  assert.match(en.savingsInfo, /rounded derived splits widen the range/i)
  assert.ok(zh.savingsInfo && !zh.savingsInfo.startsWith('savingsInfo'))
  assert.ok(zh.savedGauge && !zh.savedGauge.startsWith('savedGauge'))
  // A partial figure states its coverage and never borrows cash wording.
  assert.match(en.savedPartialNote(42), /42%/)
  assert.doesNotMatch(en.savedPartialNote(42), /cash|billed|charge|refund|credit/i)
  // The ledger keeps the self-explanatory label: it shows no tooltip.
  assert.match(en.savedTotal, /theoretical/i)
  assert.match(zh.savedTotal, /理论/)
})

test('composition shares split the prompt into fresh, read and write', () => {
  const shares = T.compositionShares({ input: 100, cacheRead: 300, cacheWrite: 100, output: 50, cacheSource: 'exact' })
  assert.equal(shares.prompt, 500)
  assert.equal(shares.output, 50)
  assert.ok(Math.abs(shares.freshFrac - 0.2) < 1e-9)
  assert.ok(Math.abs(shares.readFrac - 0.6) < 1e-9)
  assert.ok(Math.abs(shares.writeFrac - 0.2) < 1e-9)
  assert.ok(Math.abs(shares.freshFrac + shares.readFrac + shares.writeFrac - 1) < 1e-9)
})

test('composition shares stay zero without prompt tokens', () => {
  for (const bucket of [null, undefined, {}, { input: 0, output: 9 }]) {
    const shares = T.compositionShares(bucket)
    assert.equal(shares.prompt, 0)
    assert.equal(shares.freshFrac, 0)
    assert.equal(shares.readFrac, 0)
    assert.equal(shares.writeFrac, 0)
  }
})

test('composition shares split a tracked derived portion into the unknown slice', () => {
  const shares = T.compositionShares({ input: 100, cacheRead: 0, cacheWrite: 110, output: 0,
    cacheReadEvidence: 'reported', cacheWriteEvidence: 'partial', derivedCacheWrite: 100 })
  assert.equal(shares.prompt, 210)
  assert.equal(shares.read, 0)
  assert.equal(shares.write, 10, 'only the measured portion figures as usage')
  assert.equal(shares.unknown, 100, 'the reconstructed portion stays visible, not measured')
  assert.ok(Math.abs(shares.writeFrac - 10 / 210) < 1e-9)
  assert.ok(Math.abs(shares.unknownFrac - 100 / 210) < 1e-9)
})

test('composition shares keep unknown streams out of the measured slices', () => {
  const shares = T.compositionShares({ input: 100, cacheRead: 300, cacheWrite: 100, output: 50,
    cacheReadEvidence: 'unknown', cacheWriteEvidence: 'unknown' })
  assert.equal(shares.prompt, 500)
  assert.equal(shares.read, 0, 'an unattributed read is not a measurement')
  assert.equal(shares.write, 0, 'an unattributed write is not a measurement')
  assert.equal(shares.unknown, 400, 'unattributed tokens stay visible in one slice')
  assert.ok(Math.abs(shares.freshFrac + shares.unknownFrac - 1) < 1e-9)
})

const stableLive = over => ({
  bucket: { input: 100, output: 10, cacheRead: 0, cacheWrite: 0, calls: 1 },
  cacheHitPct: 0, cost: 0.001, savedSource: 'backend_summary', costSource: 'backend_summary', model: 'm', provider: 'p',
  rates: { input: 1, output: 2, cache: 0.5 }, usage: { input: 100 }, ...over
})

test('a live reading wins and is cached for its session', () => {
  const live = stableLive()
  const merged = T.mergeStableLive(null, live, 's1')
  assert.equal(merged.stale, false)
  assert.equal(merged.view, live)
  assert.equal(merged.cache.key, 's1')
  assert.equal(merged.cache.snapshot.cost, 0.001)
})

test('a transient gap shows the same-session reading as stale', () => {
  const first = T.mergeStableLive(null, stableLive(), 's1')
  const gap = T.mergeStableLive(first.cache, { ...stableLive(), bucket: null, usage: null }, 's1')
  assert.equal(gap.stale, true)
  assert.equal(gap.view.cost, 0.001)
  assert.equal(gap.view.model, 'm')
  assert.equal(gap.cache, first.cache)
})

test('a returning stream replaces the stale reading', () => {
  const first = T.mergeStableLive(null, stableLive(), 's1')
  const gap = T.mergeStableLive(first.cache, { ...stableLive(), bucket: null }, 's1')
  const back = T.mergeStableLive(gap.cache, stableLive({ cost: 0.002 }), 's1')
  assert.equal(back.stale, false)
  assert.equal(back.view.cost, 0.002)
  assert.equal(back.cache.snapshot.cost, 0.002)
})

test('a session switch never shows the previous reading', () => {
  const first = T.mergeStableLive(null, stableLive(), 's1')
  const switched = T.mergeStableLive(first.cache, { ...stableLive(), bucket: null, usage: null }, 's2')
  assert.equal(switched.stale, false)
  assert.equal(switched.view.bucket, null)
  assert.equal(switched.cache, null)
})

test('backend summary retention follows identity and runtime while local retention stays conversation keyed', () => {
  const backend = stableLive({ savedSource: 'backend_summary', costBasis: 'range', costHigh: .5 })
  const keyA = T.stableLiveRetentionKey(backend, 'identity-a', 'runtime-a', 'conversation')
  const keyB = T.stableLiveRetentionKey(backend, 'identity-a', 'runtime-b', 'conversation')
  const keyC = T.stableLiveRetentionKey(backend, 'identity-b', 'runtime-a', 'conversation')
  assert.notEqual(keyA, keyB, 'backend evidence cannot cross runtime sessions')
  assert.notEqual(keyA, keyC, 'backend evidence cannot cross connection identities')

  const first = T.mergeStableLive(null, backend, keyA)
  const gap = T.mergeStableLive(first.cache, { ...backend, bucket: null, usage: null }, keyA)
  assert.equal(gap.stale, true)
  assert.equal(gap.view.costHigh, .5, 'the same session retains its full range snapshot')
  const refused = { ...stableLive(), bucket: null, usage: null, savedSource: 'local_conversation_estimate' }
  const rejected = T.mergeStableLive(first.cache, refused,
    T.stableLiveRetentionKey(refused, 'identity-a', 'runtime-b', 'conversation'))
  assert.equal(rejected.stale, false, 'a refused new runtime scope does not restore the old backend summary')
  assert.equal(rejected.cache, null)
  assert.notEqual(T.stableLiveRetentionKey(refused, 'identity-a', 'runtime-a', 'conversation'),
    T.stableLiveRetentionKey(refused, 'identity-b', 'runtime-b', 'conversation'),
  'a retained reading must be scoped to its connection and runtime')
})

test('an empty session with no history stays empty', () => {
  const merged = T.mergeStableLive(null, { ...stableLive(), bucket: null, usage: null }, 's9')
  assert.equal(merged.stale, false)
  assert.equal(merged.view.bucket, null)
  assert.equal(merged.cache, null)
})

test('meter presence distinguishes live, recorded, updating and empty', () => {
  assert.equal(T.meterPresence(stableLive(), true), 'updating')
  assert.equal(T.meterPresence(stableLive(), false), 'live')
  assert.equal(T.meterPresence({ ...stableLive(), usage: null }, false), 'recorded')
  assert.equal(T.meterPresence({ ...stableLive(), usage: null, bucket: null }, false), 'empty')
  assert.equal(T.meterPresence(null, false), 'empty')
})

test('every sidebar string exists in English and Chinese', () => {
  const keys = ['meterLive', 'meterRecorded', 'meterUpdating', 'meterPartial', 'scopeFallbackNote', 'apiEquivalent', 'costSourceInfo',
    'totalTokens', 'promptMix', 'cacheFresh', 'cacheMethodInfo', 'exactLabel', 'estimatedLabel',
    'infoLabel', 'coverageLabel', 'coverageHelpLabel', 'coverageScopeRun', 'coverageScopeConversation',
    'savingsInfo', 'savedGauge', 'modelIdInfoLabel', 'modelIdInfo']
  for (const key of keys) {
    assert.ok(en[key] && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] && zh[key] !== key, `zh has ${key}`)
  }
  assert.equal(typeof en.sinceDate, 'function')
  assert.equal(typeof zh.sinceDate, 'function')
  assert.equal(typeof en.cacheCoverageHelp, 'function')
  assert.equal(typeof zh.cacheCoverageHelp, 'function')
  assert.equal(typeof en.partialShort, 'function')
  assert.equal(typeof zh.partialShort, 'function')
  assert.match(en.sinceDate('2026-10-31'), /2026-10-31/)
  assert.doesNotMatch(en.costSourceInfo, /invoice(?! may differ)/)
  assert.match(en.costSourceInfo, /may differ/)
})

test('the idle status-chip tooltip names SpendSense in both locales', () => {
  assert.equal(en.chipTipIdle, 'SpendSense — click for details')
  assert.equal(zh.chipTipIdle, 'SpendSense — 点击查看详情')
  for (const [language, dict] of [['en', en], ['zh', zh]]) {
    for (const key of ['chipTipIdle', 'navLabel', 'pageTitle']) {
      assert.doesNotMatch(String(dict[key]), /成本账本|Cost Ledger/,
        `${language} ${key} keeps the current brand`)
    }
  }
})

test('Overview labels separate the all-profile ledger from the active-profile estimate in both locales', () => {
  for (const [language, dict] of [['en', en], ['zh', zh]]) {
    for (const key of ['allProfiles', 'coverageUnknownShort', 'coverageUnknownNote']) {
      assert.ok(dict[key] && dict[key] !== key, `${language} has ${key}`)
    }
  }
  assert.match(en.coverageUnknownNote, /lack complete call-level coverage counters/i)
  assert.match(zh.coverageUnknownNote, /缺少完整的逐次调用覆盖计数器/)
  assert.match(en.ovRecordedScope, /all profiles.*calendar month to date/i)
  assert.match(en.ovRecordedProv, /Desktop ledger.*API-equivalent.*not charges/i)
  assert.match(en.ovRecordedProvPartial, /not charges\. Some activity has incomplete coverage/)
  assert.equal(en.ovPlansConfirmedPartial(1, 2), '1 of 2 plans confirmed. Excludes unknown fee amounts.')
  assert.match(en.ovBackendScope, /active profile.*rolling 30 days/i)
  assert.match(en.ovScopeNote, /unpriced activity is excluded from priced subtotals\./i)
  assert.doesNotMatch(en.ovScopeNote, /incomplete coverage/i)
  assert.match(zh.ovScopeNote, /未定价活动不计入已定价小计。/)
  assert.doesNotMatch(zh.ovScopeNote, /覆盖不完整/)
  assert.match(en.ovScopeNote, /different profiles and periods.*do not add/i)
  assert.match(en.ovMethodUsageBody, /all profiles in this ledger/i)
  assert.match(en.ovMethodUsageBody, /gateway-reported usage cost when supplied; otherwise.*API-equivalent rates saved at capture/i)
  assert.match(en.ovMethodUsageBody, /Both are estimates, not payments, invoices or actual provider charges/i)
  assert.match(en.ovMethodUsageBody, /active profile.*rolling last 30 days/i)
  assert.match(en.ovMethodPricingBody, /historical values are not backfilled/i)
  assert.match(en.ovMethodPricingBody, /migrated v1 buckets.*remembered model rates.*did not retain capture-time prices/i)
  assert.match(en.ovMethodChargesBody, /no per-call actual-charge evidence/i)
  assert.match(en.ovMethodChargesFaqLink, /provider’s dashboard\? See the FAQ/)
  assert.match(zh.ovMethodChargesFaqLink, /服务商面板.*常见问题/)
  assert.match(en.ovMethodFeesBody, /No currency conversion or shared-entitlement relationship is inferred/i)
  assert.match(en.ovScopeInfo, /cannot be added|not like-for-like/i)
  assert.equal(en.todayStatusNote('2026-11-22 → 2026-11-23 · Europe/London', false),
    'Usage · 2026-11-22 → 2026-11-23 · Europe/London · API-equivalent')
  assert.match(zh.ovRecordedScope, /所有配置文件.*本日历月至今/)
  assert.match(zh.ovRecordedProv, /并非服务商费用/)
  assert.match(zh.ovRecordedProvPartial, /并非服务商费用。部分活动的覆盖不完整/)
  assert.equal(zh.ovPlansConfirmedPartial(1, 2), '2 个账户中 1 个方案已确认。不含未知费用金额。')
  assert.match(zh.ovBackendScope, /当前配置文件.*滚动 30 天/)
  assert.match(zh.ovScopeNote, /覆盖的配置文件和周期不同，请勿相加/)
  assert.match(zh.ovMethodUsageBody, /桌面总额.*所有配置文件/)
  assert.match(zh.ovMethodUsageBody, /网关提供用量成本.*否则使用记录时保存的 API 等值费率/)
  assert.match(zh.ovMethodUsageBody, /两者都是估算，并非付款、发票或实际服务商费用/)
  assert.match(zh.ovMethodPricingBody, /不会回填历史数据/)
  assert.match(zh.ovMethodPricingBody, /迁移的 v1 记录.*先前保存的模型费率.*未保存记录时的价格/)
  assert.equal(zh.todayStatusNote('2026-11-22 → 2026-11-23 · Europe/London', false),
    '用量 · 2026-11-22 → 2026-11-23 · Europe/London · API 等值')

  const today = {
    totals: { list_usd: 3.75, unpriced_tokens: 0, unpriced_calls: 0,
      economics: { api_equivalent_basis: 'exact' } },
    window: { since_local: '2026-11-22', until_local: '2026-11-23', timezone: 'Europe/London' }
  }
  const translate = language => (key, ...args) => {
    const entry = T.I18N[language][key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  const englishChip = T.desktopTodayText(today, translate('en'))
  const chineseChip = T.desktopTodayText(today, translate('zh'))
  assert.equal(englishChip, 'Today $3.75')
  assert.equal(chineseChip, '今日 $3.75')
  assert.equal(T.desktopTodayTooltip(today, translate('en')),
    'Usage · 2026-11-22 → 2026-11-23 · Europe/London · API-equivalent')
  assert.equal(T.desktopTodayText(today, translate('en'), true), 'Today · filtered $3.75')
  assert.equal(T.desktopTodayText(today, translate('zh'), true), '今日 · 已筛选 $3.75')
  assert.equal(T.desktopTodayTooltip(today, translate('en'), true),
    'Filtered Usage · 2026-11-22 → 2026-11-23 · Europe/London · API-equivalent')
  assert.equal(T.desktopTodayTooltip(today, translate('zh'), true),
    '筛选后的用量 · 2026-11-22 → 2026-11-23 · Europe/London · API 等值')
  assert.equal(T.desktopTodayAmount({ totals: { list_usd: 3.75, unpriced_calls: 1 } }), '$3.75')
  assert.equal(T.desktopTodayAmount({ totals: { list_usd: 3.75, missing_usage_calls: 1 } }), '$3.75')
  assert.equal(T.desktopTodayAmount({ totals: { list_usd: null } }), '—')
  assert.equal(T.desktopTodayText(null, translate('en')), 'Today —')
  assert.equal(T.desktopTodayTooltip(null, translate('en')), 'Usage for today is unavailable.')
})

test('every ledger tab string exists in English and Chinese', () => {
  const keys = ['tabOverview', 'tabUsage', 'tabCosts', 'tabProjects', 'tabMemberships', 'tabReports', 'tabNews', 'tabSettings', 'tabAbout']
  for (const key of keys) {
    assert.ok(en[key] && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] && zh[key] !== key, `zh has ${key}`)
  }
  assert.deepEqual(keys.map(key => en[key]),
    ['Overview', 'Usage', 'Costs', 'Projects', 'Memberships', 'Reports', 'Model News', 'Settings', 'About & Support'])
  assert.deepEqual(keys.map(key => zh[key]),
    ['总览', '用量', '费用', '项目', '会员', '报告', '模型动态', '设置', '关于与支持'])
})

test('every costs string exists in English and Chinese', () => {
  const keys = ['costsPricing', 'costsPricingNoSource', 'costsPricingAge', 'costsPricingNoDate',
    'costsPricingStale', 'costsPricingTitle', 'costsPricingSourceCatalogue', 'costsPricingSourceSnapshot',
    'costsAttentionTitle', 'costsAttentionHint', 'costsAttentionFix', 'costsAttentionHistory',
    'costsAttentionUnavailable', 'costsAttentionEmpty', 'costsAttentionAccounts', 'costsAttentionViewLog',
    'costsAttentionFixHint', 'costsAttentionHistoryHint', 'costsAttentionUnavailableHint',
    'costsTitle', 'costsSubtitle', 'costsMembershipTitle',
    'costsMembershipIntro', 'costsSavedMemberships', 'costsMembershipCount', 'costsCombinedFees',
    'costsLoading', 'costsBasisCatalogue', 'costsBasisCustom', 'costsBasisDeclared', 'costsBasisUnpriced',
    'costsEmpty', 'costsLegacyIgnored', 'costsEvidenceTitle', 'costsEvidenceIntro', 'costsEvidenceLoading',
    'costsFooterNote', 'costsEntAllowance', 'costsEntAllowances', 'costsEntRestricted', 'costsEntEffective',
    'costsEntAnyTime', 'costsEntOngoing', 'billEvProviderLabel', 'billEvProviderExplain', 'billEvProviderEmpty',
    'billEvApiLabel', 'billEvApiExplain', 'billEvApiEmpty', 'billEvCreditsLabel', 'billEvCreditsExplain',
    'billEvCreditsEmpty', 'billEvCashLabel', 'billEvCashExplain', 'billEvCashEmpty', 'billEvFeeLabel',
    'billEvFeeExplain', 'billEvFeeEmpty']
  for (const key of keys) {
    assert.ok(en[key] !== undefined && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
  }
  // The English composites keep their exact pre-localisation wording.
  assert.equal(en.costsPricing('WolfMark catalogue', '3 h old', ' · stale'),
    'Pricing: WolfMark catalogue · 3 h old · stale · sources and privacy')
  assert.equal(en.costsPricingAge(3), '3 h old')
  assert.equal(en.costsMembershipCount(2, 3), '2 of 3')
  assert.equal(en.costsLegacyIgnored(1),
    '1 old subscription arrangement(s) remain stored but are excluded. Choose each plan in Memberships to keep one authoritative record.')
  assert.equal(en.costsEntAllowances('Nightly $5.00'), 'plan allowances: Nightly $5.00 (usage in Memberships)')
  assert.equal(en.costsAttentionAccounts(1), '1 account')
  assert.equal(en.costsAttentionAccounts(3), '3 accounts')
  // The Chinese composites interpolate every argument.
  assert.match(zh.costsPricing('WolfMark 目录', '3 小时前', ' · 已过期'), /价格：/)
  assert.equal(zh.costsMembershipCount(2, 3), '2 / 3')
  assert.match(zh.costsEntEffective('2026-01-01', '持续有效'), /有效期/)
  assert.equal(zh.costsAttentionAccounts(2), '2 个帐户')
})

test('billing evidence and entitlement summaries follow the chosen language', () => {
  const translator = language => (key, ...args) => {
    const entry = T.I18N[language][key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  const rows = T.billingEvidence({ evidence: { provider_reported: { usd: 1 } } }, translator('zh'))
  assert.equal(rows[0].label, '服务商上报费用')
  assert.equal(rows[0].empty, '未记录')
  assert.equal(rows[0].usd, 1)
  assert.equal(rows[0].basis, 'none')
  const account = { plan: { entitlements: { windows: [{ id: 'w', label: 'Nightly', amount: 5, currency: 'USD' }] },
    model_restrictions: ['m1'], effective: { effective_from: '2026-01-01' } } }
  assert.equal(T.membershipEntitlementSummary(account),
    'plan allowances: Nightly · USD 5.00 allowance (usage in Memberships) · restricted models: m1 · effective 2026-01-01 to ongoing')
  assert.equal(T.membershipEntitlementSummary(account, translator('zh')),
    '方案额度：Nightly · USD 5.00 额度（用量见“会员”） · 受限模型：m1 · 有效期 2026-01-01 至 持续有效')
})

test('every advanced-rule string exists in English and Chinese', () => {
  const keys = ['advRulesErrNoDraft', 'advRulesErrName', 'advRulesErrProvider', 'advRulesErrKind',
    'advRulesErrUnknownFee', 'advRulesErrFeeNumber', 'advRulesErrAllowanceNumber', 'billErrConflict',
    'billErrValidation', 'billErrAuth', 'billErrUnavailable', 'billErrSave', 'billErrUncertain', 'billKindApi', 'billKindPrepaid',
    'billKindCustom', 'billKindUnknown', 'advRulesSaved', 'advRulesRemoved', 'advRulesTitle', 'advRulesIntro',
    'advRulesLegacy', 'advRulesAdd', 'advRulesRefreshing', 'advRulesRefresh', 'advRulesLoading',
    'advRulesCustomRate', 'advRulesModelAllowance', 'advRulesAllowance', 'advRulesNoAllowance', 'advRulesEdit',
    'advRulesDelete', 'advRulesEmpty', 'advRulesEditTitle', 'advRulesNewTitle', 'advRulesFieldName',
    'advRulesPhName', 'advRulesFieldLabel', 'advRulesPhOptional', 'advRulesFieldProvider', 'advRulesFieldModel',
    'advRulesFieldKind', 'advRulesFieldAllowance', 'advRulesFieldAllowanceModel', 'advRulesFieldCycleDay',
    'advRulesFieldFrom', 'advRulesFieldTo', 'advRulesFieldRateInput', 'advRulesFieldRateOutput',
    'billingDayChoose', 'billingDayUnset', 'billingDateChoose',
    'advRulesFieldRateCache', 'advRulesEstimatesNote', 'advRulesSave', 'advRulesCancel']
  for (const key of keys) {
    assert.ok(en[key] !== undefined && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
  }
  // The English composites keep their exact pre-localisation wording.
  assert.equal(en.advRulesLegacy(2),
    '2 legacy subscription arrangement(s) are retained for reference and excluded from all fee totals. Choose those plans in Memberships.')
  assert.equal(en.advRulesCustomRate('$1.50', '$3.00'), 'Custom input $1.50 / output $3.00 per million tokens')
  assert.equal(en.advRulesModelAllowance('m', '$5.00'), 'm: $5.00 allowance')
  assert.equal(en.advRulesAllowance('$5.00'), '$5.00 allowance')
  // The Chinese composites interpolate every argument.
  assert.match(zh.advRulesLegacy(2), /2 个旧订阅安排/)
  assert.match(zh.advRulesCustomRate('$1.50', '$3.00'), /每百万令牌/)
  assert.match(zh.advRulesModelAllowance('m', '$5.00'), /额度/)
})

test('billing validators and errors follow the chosen language', () => {
  const translator = language => (key, ...args) => {
    const entry = T.I18N[language][key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  assert.deepEqual(T.profileDraftErrors({}, translator('zh')),
    ['需要填写简称。', '需要填写供应商线路。', '请选择该线路的付费方式。'])
  assert.deepEqual(T.profileDraftErrors(null, translator('zh')), ['无草稿'])
  assert.deepEqual(T.profileDraftErrors({}),
    ['A short name is required.', 'A provider route is required.', 'Choose how this route is paid for.'])
  assert.match(T.billingErrorMessage(new Error('conflict: stale'), translator('zh')), /重新加载/)
  assert.match(T.billingErrorMessage(new Error('boom'), translator('zh')), /后端日志/)
  assert.match(T.billingErrorMessage(new Error('conflict: stale')), /Reload, then save again/)
  assert.match(T.billingErrorMessage(new Error('503 billing_write_uncertain: reload')), /may have been saved.*Reload/)
  assert.match(T.billingErrorMessage(new Error('503 billing_write_uncertain: reload'), translator('zh')), /重新加载/)
})

test('billing dates show a readable calendar day without changing the stored timestamp', () => {
  const stored = '2026-11-29T23:30:00-08:00'
  assert.deepEqual(T.billingDateDisplay(stored, 'en'), { day: '2026-11-29', text: '29 Nov 2026' })
  assert.match(T.billingDateDisplay(stored, 'zh').text, /2026年11月29日/)
  assert.deepEqual(T.billingDateDisplay('2026-02-29', 'en'), { day: '', text: '' })
  assert.deepEqual(T.billingDateDisplay(null, 'en'), { day: '', text: '' })
  assert.equal(T.profilePayload({ id: 'rule', effective_from: stored }).effective_from, stored)
})

test('every settings string exists in English and Chinese', () => {
  const keys = ['tabListLabel', 'settingsNotifyPrefsReset', 'settingsNotifyPrefsFailed',
    'settingsNotifyDataCleared', 'settingsNotifyDataFailed', 'settingsNotifyModelsOk',
    'settingsNotifyModelsFailed', 'settingsNotifyCatalogueOk', 'settingsNotifyCatalogueFailed',
    'settingsNotifyLiveOff', 'settingsTitle', 'settingsSubtitle', 'settingsNavLabel', 'settingsPrivacyHeading',
    'settingsPrivacyP1', 'settingsPrivacyP2', 'settingsPrivacyP3', 'settingsPrivacyP4',
    'settingsPricingHeading', 'settingsPricingUnavailable', 'settingsPricingSourceLabel',
    'settingsPricingNoSource', 'settingsPricingDate', 'settingsPricingNoDate', 'settingsPricingAge',
    'settingsPricingStale', 'settingsPricingRefreshNote', 'settingsChecking', 'settingsRefreshPricing',
    'settingsCapturedCosts', 'settingsCatalogueFeed', 'settingsCatalogueLive', 'settingsCatalogueBundled',
    'settingsCatalogueVersion', 'settingsCatalogueGenerated', 'settingsCatalogueFetched',
    'settingsCatalogueFetchedAt', 'settingsCentralAlert', 'settingsCentralUpdate', 'settingsCentralHeldBack',
    'settingsCatalogueTotals', 'settingsRefreshCatalogue', 'settingsSourceRegister', 'settingsSourceNoDate',
    'settingsCatalogueProvenanceUnavailable', 'settingsModelsHeading', 'settingsModelsExplain',
    'settingsAutoRefreshToggle', 'settingsModelsConfirmText', 'settingsModelsConfirm', 'settingsCancel',
    'settingsRefreshModels', 'settingsDiagnosticsHeading', 'settingsDiagnosticsVersions',
    'settingsDiagnosticsBackend', 'settingsDiagnosticsChecking', 'settingsDiagnosticsNoBackend',
    'settingsHealthFailed', 'settingsHealthReady', 'settingsHealthUnavailable', 'settingsDiagnosticsRecent',
    'settingsDiagnosticsEmpty', 'settingsDiagnosticsNote', 'settingsRecoveryHeading',
    'settingsRecoveryPrefsExplain', 'settingsRecoveryPrefsConfirmText', 'settingsRecoveryPrefsConfirm',
    'settingsResetPrefs', 'settingsRecoveryDataExplain', 'settingsRecoveryBackupText',
    'settingsRecoveryDataConfirm', 'settingsCopyBackup', 'settingsAboutVersion',
    'settingsAboutCredit', 'settingsAboutContact', 'settingsLinkWolfmark',
    'settingsLinkRepo', 'settingsLinkBug', 'settingsLinkFeature', 'settingsLinkDocs',
    'settingsAboutLicenceHeading', 'settingsAboutLicenceText', 'settingsAboutCatalogueNote',
    'settingsPricingMethodHeading', 'settingsModelsDetailHeading', 'settingsDataDetailHeading',
    'settingsDiagnosticsContract', 'settingsDiagnosticsRevision', 'settingsDiagnosticsDigest',
    'settingsDiagnosticsCopy', 'settingsDiagnosticsCopied', 'settingsDiagnosticsCopyFailed',
    'aboutTitle', 'aboutSubtitle', 'aboutIntro', 'aboutDeveloper', 'aboutActionsHeading',
    'aboutActionDocsDesc', 'aboutLinkHelp', 'aboutActionHelpDesc', 'aboutActionBugDesc',
    'aboutActionFeatureDesc', 'aboutActionRepoDesc', 'aboutActionWolfmarkDesc',
    'aboutSupportHeading', 'aboutSupportBody', 'aboutSupportCta', 'aboutSupportNote',
    'aboutActionsHelpGroup', 'aboutActionsContributeGroup', 'aboutActionsWolfmarkGroup',
    'aboutFaqHeading',
    'aboutMoreHeading', 'aboutFaqMismatchQ', 'aboutFaqMismatchA1', 'aboutFaqMismatchA2',
    'aboutFaqConnectionQ', 'aboutFaqConnectionA',
    'aboutFaqEquivalentQ', 'aboutFaqEquivalentA', 'aboutFaqExpenditureQ', 'aboutFaqExpenditureA', 'aboutFaqExpenditureA2',
    'aboutFaqBenefitQ', 'aboutFaqBenefitA', 'aboutFaqCodexWritesQ', 'aboutFaqCodexWritesA1',
    'aboutFaqCodexWritesA2', 'aboutFaqAppServerQ', 'aboutFaqAppServerA1', 'aboutFaqAppServerA2',
    'aboutFaqAppServerPr1', 'aboutFaqAppServerPr2', 'aboutFaqAuxiliaryQ', 'aboutFaqAuxiliaryA',
    'aboutFaqPricingQ', 'aboutFaqPricingA', 'aboutFaqStorageQ', 'aboutFaqStorageA1',
    'aboutFaqStorageA2',
    'aboutFaqCacheQ', 'aboutFaqTroubleshooting', 'aboutPrivacyHeading', 'aboutPrivacyBody',
    'ovMethodChargesFaqLink', 'settingsPanePlacement']
  for (const key of keys) {
    assert.ok(en[key] !== undefined && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
  }
  // The English composites keep their exact pre-localisation wording.
  assert.equal(en.settingsCatalogueVersion('Live', '2026-11-04.3', ' · generated X'),
    'Live membership catalogue 2026-11-04.3 · generated X')
  assert.equal(en.settingsCentralAlert('stale', true),
    'Central catalogue: stale The cached live catalogue is shown.')
  assert.equal(en.settingsCatalogueTotals(58, 50, 5, 3),
    '58 plans · 50 verified prices · 5 provisional · 3 without a published fee')
  // The retired segment is omitted when zero (older responses and 4-arg calls
  // render byte-identically); the activated catalogue reconciles visibly.
  assert.equal(en.settingsCatalogueTotals(58, 50, 5, 3, 0),
    '58 plans · 50 verified prices · 5 provisional · 3 without a published fee')
  assert.equal(en.settingsCatalogueTotals(66, 52, 0, 13, 1),
    '66 plans · 52 verified prices · 0 provisional · 1 retired · 13 without a published fee')
  assert.equal(en.settingsAboutVersion('0.6.19'), 'SpendSense 0.6.19')
  // Proper names survive in both languages; the legal credit is identical.
  assert.match(en.settingsPrivacyP2, /models\.dev/)
  assert.match(zh.settingsPrivacyP2, /models\.dev/)
  assert.match(en.settingsAboutCredit, /WolfMark Ltd/)
  assert.match(en.settingsAboutCredit, /AFei/)
  assert.equal(zh.settingsAboutCredit, en.settingsAboutCredit)
  // The Chinese composites interpolate every argument.
  assert.match(zh.settingsCatalogueVersion('实时', '2026-11-04.3', ' · 生成于X'), /实时会员目录/)
  assert.match(zh.settingsCatalogueTotals(58, 50, 5, 3), /58 个方案/)
  assert.equal(zh.settingsCatalogueTotals(58, 50, 5, 3, 0),
    zh.settingsCatalogueTotals(58, 50, 5, 3))
  assert.match(zh.settingsCatalogueTotals(66, 52, 0, 13, 1), /1 个已停售/)
  assert.equal(zh.settingsAboutVersion('0.6.19'), 'SpendSense 0.6.19')
  // WP12: the subtitle scans operational-first, and the licence disclosure
  // names the exact distribution terms from NOTICE (GPL-3.0, no "or later").
  assert.match(en.settingsSubtitle, /Budgets, pricing, updates/)
  assert.match(zh.settingsSubtitle, /预算、价格、更新/)
  assert.match(en.settingsAboutLicenceText, /GPL-3\.0/)
  assert.match(en.settingsAboutLicenceText, /LICENSE/)
  assert.match(en.settingsAboutLicenceText, /Apache License 2\.0/)
  assert.match(zh.settingsAboutLicenceText, /GPL-3\.0/)
  assert.match(zh.settingsAboutLicenceText, /licenses\/Apache-2\.0\.txt/)
  // Support labels name destinations, never a response promise.
  for (const key of ['settingsLinkWolfmark', 'settingsLinkRepo', 'settingsLinkBug', 'settingsLinkFeature', 'settingsLinkDocs', 'settingsAboutContact', 'aboutLinkHelp']) {
    assert.doesNotMatch(en[key], /24\/7|guarantee|within .*hour/i)
  }
  // The About hub states the voluntary nature of contributions explicitly.
  assert.match(en.aboutSupportBody, /voluntary contribution/i)
  assert.match(en.aboutSupportNote, /not charitable donations/i)
  assert.match(en.aboutSupportNote, /no guaranteed rewards/i)
  assert.match(zh.aboutSupportNote, /不是慈善捐赠/)
  assert.match(en.aboutFaqMismatchQ, /amount I was charged/)
  assert.match(en.aboutFaqMismatchA1, /same account and dates/)
  assert.match(en.aboutFaqMismatchA2, /time out and retry/)
  assert.match(zh.aboutFaqMismatchA2, /超时后可能会重试/)
  assert.match(en.aboutFaqConnectionA, /Restart Hermes fully and reopen the pane/)
  assert.match(en.aboutFaqConnectionA, /desktop backend service as well as the gateway/)
  assert.match(zh.aboutFaqConnectionA, /桌面后端服务和网关/)
  assert.match(zh.aboutFaqConnectionA, /仅重启网关可能会让旧代码继续运行/)
  // The extended FAQ keeps owner financial terminology in both languages.
  assert.match(en.aboutFaqEquivalentA, /comparison price/)
  assert.match(en.aboutFaqExpenditureA, /estimate of actual spend/)
  assert.match(en.aboutFaqExpenditureA2, /confirmed per-call charge/)
  assert.match(en.aboutFaqExpenditureA2, /at the input rate/)
  for (const key of ['unpricedReads', 'unpricedWrites', 'unpricedCache']) {
    assert.match(en[key], /Estimated cache/)
    assert.match(zh[key], /估算/)
  }
  assert.match(en.aboutFaqExpenditureA2, /rate-based valuations/)
  assert.match(zh.aboutFaqExpenditureA2, /已确认的逐次费用/)
  assert.match(en.aboutFaqBenefitA, /before write costs/)
  assert.match(en.aboutFaqBenefitA, /Theoretical net savings subtracts/)
  assert.match(zh.aboutFaqBenefitA, /理论净节省/)
  assert.match(en.aboutFaqCodexWritesA1, /GPT-6\.1 Terra calls made via OpenRouter/)
  assert.match(en.aboutFaqCodexWritesA2, /monitoring upstream OpenAI reporting/)
  assert.match(en.aboutFaqAppServerA1, /fully supported/)
  assert.match(en.aboutFaqAppServerPr1, /#123978/)
  assert.match(en.aboutFaqAppServerPr2, /#130353/)
  assert.match(en.aboutFaqStorageA2, /180 days/)
  assert.match(en.aboutFaqStorageA2, /every six hours while idle/)
  assert.match(en.aboutFaqStorageA2, /without that API can retain expired rows/)
  assert.match(zh.aboutFaqEquivalentQ, /API 等值/)
  assert.match(zh.aboutFaqExpenditureQ, /API 支出/)
  assert.match(zh.aboutFaqBenefitQ, /缓存读取收益/)
  assert.match(zh.aboutFaqCodexWritesA1, /GPT-6\.1 Terra/)
  assert.match(zh.aboutFaqAppServerPr1, /#123978/)
  assert.match(zh.aboutFaqAppServerPr2, /#130353/)
  assert.match(zh.aboutFaqPricingA, /未定价/)
  assert.match(zh.aboutFaqStorageA2, /180 天/)
  assert.match(zh.aboutFaqStorageA2, /每六小时清理一次/)
  assert.match(zh.aboutFaqStorageA2, /没有该接口的宿主在闲置时可能保留过期记录/)
  assert.equal(en.settingsDiagnosticsContract(4), 'Backend contract 4')
  assert.equal(en.tabAbout, en.aboutTitle)
})

test('WP42 population and cache-evidence disclosures have English and Chinese parity', () => {
  const keys = ['tokenEvidence_reported', 'tokenEvidence_partial', 'tokenEvidence_unknown',
    'tokenEvidence_derived', 'tokenEvidence_estimated', 'cacheEvidenceSummary',
    'unclassifiedPromptTokens', 'inclUnknownPrompt', 'inclEstimatedCache', 'inclPartialCache', 'scopeMainCalls', 'scopeSession',
    'nativeWriteAssumption', 'nativeWriteTested', 'coverageScopeMainCalls',
    'coverageScopeLocalConversation', 'cacheRateAllCalls', 'cacheRateReportedCalls',
    'cacheRatePopulationNote',
    'sessionEvidenceNote', 'sessionSavingsSourceNote', 'localEstimateScopeNote',
    'savedBackendNote', 'savedLocalRunNote',
    'savedUpperBoundNote', 'savedLowerBoundNote', 'savedRangeNote',
    'usagePopulationEvidenceNote', 'rpEvidenceNote', 'usageCacheFormula', 'src_backend_summary',
    'savingsRangeValue', 'savingsUpperBoundValue', 'savingsLowerBoundValue', 'savingsBoundValue',
    'usageEconBoundDetail', 'usageStatSavingsBoundHint', 'costsCacheBoundedTag',
    'costsCacheBoundedCoverageUnknownTag', 'costsCacheBoundNote']
  for (const key of keys) {
    assert.ok(en[key] !== undefined && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
  }
  assert.match(en.sessionSavingsSourceNote, /not billed or subscription savings/)
  assert.equal(en.scopeSession, 'This session · all recorded calls')
  assert.equal(zh.scopeSession, '当前会话 · 所有已记录调用')
  assert.match(en.readBenefitSessionExplanation, /this session/)
  assert.match(en.localEstimateScopeNote, /Population unverified/)
  assert.match(en.coverageScopeLocalConversation, /locally recorded conversation; population unverified/)
  assert.match(zh.localEstimateScopeNote, /主／辅助总体未验证/)
  assert.match(zh.coverageScopeLocalConversation, /总体分类尚未验证的本地记录对话/)
  assert.match(en.usagePopulationEvidenceNote, /unclassified calls are not assumed to be main/)
  assert.match(zh.rpEvidenceNote, /不是供应商费用或订阅节省/)
})

test('every usage panel string exists in English and Chinese', () => {
  const panelKeys = ['usageDonutAction', 'usageLegendInspectOther', 'usageLegendProviders',
    'usageLegendModels', 'usageLegendFilter', 'usageLegendInspectTitle', 'usageLegendApplyTitle',
    'usageDistTitle', 'usageDistSubtitle', 'usageSegDistribution', 'usageSegCost', 'usageSegTokens',
    'usageSegDistBy', 'usageSegModel', 'usageSegProvider', 'usageDistEmptyCost', 'usageDistEmptyTokens',
    'usageDistRemainder', 'usageDistFooterCost', 'usageDistFooterTokens',
    'usageDistFooterNote', 'usageTrendPoint', 'usageTrendTitle', 'usageTrendPanelTitle', 'usageTrendSubtitle',
    'usageSegTrend', 'usageTrendAria', 'usageTrendHint', 'usageTrendUnstacked', 'usageTrendTotal',
    'usageTrendStream', 'usageTrendEmpty', 'usageTrendFooterCost', 'usageTrendFooterTokens', 'usageDelegBar',
    'usageDelegBarAria', 'usageDelegTitle', 'usageDelegSubtitle', 'usageSegDelegScope', 'usageSegAll',
    'usageSegParent', 'usageSegSubagents', 'usageDelegParent', 'usageDelegSubagents', 'usageDelegKnown',
    'usageDelegCache', 'usageDelegBusiest', 'usageDelegOpWorkers', 'usageDelegUnattributed', 'usageDelegNote',
    'usageDelegFooter', 'usageRankTitle', 'usageRankSubtitle', 'usageSegRankBy', 'usageSegHitRate',
    'usageSegVolume', 'usageRankAria', 'usageRankHint', 'usageRankRowAria', 'usageRankRowTitle',
    'usageRankRowSub', 'usageRankFooter', 'usageRankModeSavings', 'usageRankModeVolume', 'usageRankModeRate',
    'usageCompTitle', 'usageCompSubtitle', 'usageSegComposition', 'usageSegStacked', 'usageSegDoughnut',
    'usageDonutAllStreams', 'usageCompTokensTotal', 'usageCompAria', 'usageCompSvgPart', 'usageCompPartTitle',
    'usageCompSelect', 'usageCompFocus', 'usageCompNoteCacheRead', 'usageCompNoteCacheWrite',
    'usageCompNoteInput', 'usageCompNoteOutput', 'usageCompEmpty', 'usagePricingNone', 'usagePricingUnpriced',
    'usagePricingPartial', 'usagePricingFallback', 'usagePricingComplete', 'usageInsightDriver',
    'usageInsightDriverText', 'usageInsightVerdict', 'usageInsightVerdictLoss', 'usageInsightVerdictSave',
    'usageInsightDelegated', 'usageInsightDelegatedText', 'usageDelta', 'usageStreamInput', 'usageStreamOutput',
    'usageStreamCacheRead', 'usageStreamCacheWrite', 'usageOther', 'usageUnknown', 'usageUnknownModel',
    'usageUnknownProviderCap', 'usageSegColumns', 'usageSegCore', 'usageExplorerTitle', 'usageExplorerSubtitle',
    'usageExplorerTop25Tip', 'usageExplorerShowAllTip', 'usageExplorerTop25', 'usageExplorerShowAll',
    'usageExplorerExportTip', 'usageExplorerExport', 'usageExplorerBadge', 'usageExplorerCaption',
    'usageExplorerSortBy', 'usageExplorerSortLabel', 'usageColModel', 'usageColProvider', 'usageColCalls',
    'usageColTokens', 'usageColInput', 'usageColOutput', 'usageColReasoning', 'usageColRead', 'usageColWrite',
    'usageColCacheRate', 'usageColSavings', 'usageColApiCost', 'usageColPerCall', 'usageColPerMillion',
    'usageColPricing', 'usageColBilling', 'usageExplorerBillingTitle', 'usageExplorerCacheTitle',
    'usageExplorerPartial', 'usageExplorerUnitUnknown', 'usageExplorerPricingTitle', 'usageExplorerShowingAll',
    'usageExplorerShowingTop', 'usageExplorerFooter', 'usageEconTitle', 'usageEconNetSavings',
    'usageEconNetCoverage', 'usageEconBoundDetail',
    'usageEconWithoutCache', 'usageEconWithCache', 'usageEconBarAria', 'usageEconExplainRates',
    'usageEconExplainNet', 'usageFilterPeriod',
    'usageFilterPeriodTip', 'usagePeriodToday', 'usagePeriodWeek', 'usagePeriodMonth', 'usagePeriodQuarter',
    'usagePeriodYear', 'usageFilterModel', 'usageFilterModelName', 'usageFilterProvider',
    'usageFilterProviderName', 'usageFilterSurface', 'usageFilterSurfaceName', 'usageFilterTask',
    'usageFilterTaskName', 'usageFilterTip', 'usageFilterAll', 'usageFilterParentOp', 'usageFilterOpTip',
    'usageFilterAllOps', 'usageFilterWho', 'usageFilterDelegTip', 'usageFilterEveryone',
    'usageFilterDirectOnly', 'usageFilterSubagentsOnly', 'usageFilterAuxOnly', 'usageFilterUnattributedOnly',
    'usageFilterClear', 'usageFilterAdvanced', 'usageFilterActiveNote', 'usageFilterRemove', 'usageFilterChip',
    'usageFilterChipModel', 'usageFilterChipProvider', 'usageFilterChipSurface',
    'usageFilterChipTask', 'usageFilterChipParent', 'usageFilterChipScope',
    'usageFilterScopeDirect', 'usageFilterScopeSubagent', 'usageFilterScopeAuxiliary',
    'usageFilterScopeUnattributed',
    'usageGranDay', 'usageGranHour',
    'usageBaselineUnavailable', 'usageBaselineLoading', 'usageBaselineEstimateNote', 'usageBaselineTotals',
    'usageBaselineEmpty', 'usageLoadTitle', 'usageLoadStale', 'usageLoadFallback', 'usageRetryTip',
    'usageLoading', 'usageStatApiEquiv', 'usageStatApiInfo', 'usageKpiMoney', 'usageKpiActivity', 'usageStatApiExtra', 'usageStatSavings', 'usageStatSavingsHint',
    'usageStatSavingsExtra', 'usageStatTokens', 'usageStatCalls', 'usageStatTokensExtra',
    'usageStatCoverage', 'usageStatCoverageHint', 'usageInsightsAria', 'usageBillingTitle',
    'usageBillingLabel', 'usageBillingComplete', 'usageBillingPartial', 'usageBillingNote', 'usageWindowDash',
    'usageWindowPending', 'usageUnpricedAlert', 'usageEmptyTitle', 'usageEmptyBody',
    'usageEmptyShowDesktop', 'usageEmptyClear', 'usageNoData', 'usageRecordingLine', 'usageRecordingPending',
    'usageCacheFormula', 'usageMethodFaqLink', 'usageMethodologyTitle', 'usageBaselineSummaryTitle']
  for (const key of panelKeys) {
    assert.ok(en[key] !== undefined && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
  }
  assert.match(en.usageStatApiInfo, /API-rate value of all recorded usage.*including usage covered by a membership/i)
  assert.match(zh.usageStatApiInfo, /全部已记录用量.*包括会员覆盖的用量/)
  assert.equal(en.usageDonutAction(true, 'Input', '1K', '50%'), 'Inspect Input: 1K, 50%')
  assert.equal(en.usageTrendPoint('t', '$1', 0), 't: $1')
  assert.equal(en.usageRankFooter(8, 'weighted rate'),
    'Top 8 by weighted rate. All models remain available in the explorer.')
  assert.match(zh.usageCompFocus('输入', '1K', '50%', '注'), /占全部令牌的/)
  assert.equal(en.usageFilterAdvanced(0), 'Advanced filters')
  assert.equal(en.usageFilterAdvanced(2), 'Advanced filters · 2 active')
  assert.equal(zh.usageFilterAdvanced(0), '高级筛选')
  assert.equal(zh.usageFilterAdvanced(2), '高级筛选 · 2 项已选')
  assert.equal(en.usageLegendFilter('m', 'p'), 'Filter m via p')
  assert.equal(en.usageLegendFilter('m', 'p', '$1.00'), 'Filter m via p · $1.00')
  assert.equal(zh.usageLegendFilter('m', 'p', '1,000'), '按 m（经 p）筛选 · 1,000')
})

test('granularity and filter-chip labels translate while English stays identical', () => {
  const t = language => (key, ...args) => {
    const entry = T.I18N[language][key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  assert.equal(en.usageTrendSubtitle(en.usageGranDay, 'UTC'), 'Timestamped calls · day buckets · UTC')
  assert.equal(en.usageTrendSubtitle(en.usageGranHour, 'UTC'), 'Timestamped calls · hour buckets · UTC')
  assert.equal(zh.usageTrendSubtitle(zh.usageGranDay, 'UTC'), '带时间戳调用 · 日分桶 · UTC')
  assert.equal(zh.usageTrendSubtitle(zh.usageGranHour, 'UTC'), '带时间戳调用 · 小时分桶 · UTC')
  for (const [key, english, chinese] of [['model', 'model', '模型'], ['provider', 'provider', '供应商'],
      ['surface', 'surface', '位置'], ['task', 'task', '任务'], ['parent', 'parent', '父操作'],
      ['scope', 'scope', '范围']]) {
    assert.equal(T.usageFilterChipName(key, t('en')), english)
    assert.equal(T.usageFilterChipName(key, t('zh')), chinese)
  }
  assert.equal(T.usageFilterChipName('future', t('zh')), 'future')
  assert.equal(en.usageFilterChip(en.usageFilterChipModel, 'm1'), 'model: m1 ×')
  assert.equal(zh.usageFilterChip(zh.usageFilterChipModel, 'm1'), '模型：m1 ×')
  for (const [value, english, chinese] of [['direct', 'direct', '直接'], ['subagent', 'subagent', '子代理'],
      ['auxiliary', 'auxiliary', '辅助'], ['unattributed', 'unattributed', '未归属']]) {
    assert.equal(T.usageFilterChipValue('scope', value, t('en')), english)
    assert.equal(T.usageFilterChipValue('scope', value, t('zh')), chinese)
  }
  // Non-scope values are user data and pass through untouched.
  assert.equal(T.usageFilterChipValue('model', 'm1', t('zh')), 'M1')
  assert.equal(T.usageFilterChipValue('scope', 'future', t('zh')), 'future')
})

test('the unpriced note has no stray brace', () => {
  assert.equal(en.unpricedNote(5), '5 tokens had no known rate and are not in the total.')
  assert.ok(!en.unpricedNote(5).includes('}'))
})

test('the InfoTip indicator is compact while its hit area stays accessible', () => {
  // The interactive box keeps its full size for pointer and keyboard users.
  assert.match(T.METER_CSS, /\.wm-info-btn\{[^}]*width:24px;height:24px/)
  // The visible ring stays small inside the larger interactive box.
  assert.match(T.METER_CSS, /\.wm-info-btn::after\{[^}]*width:max\(9px,\.58em\);height:max\(9px,\.58em\)/)
  assert.match(T.METER_CSS, /\.wm-info-btn::after\{[^}]*pointer-events:none/)
  // Hover and focus still recolour the ring; focus keeps its outline.
  assert.match(T.METER_CSS, /\.wm-info-btn:hover::after,\.wm-info-btn:focus-visible::after\{[^}]*border-color:var\(--wm-action\)/)
  assert.match(T.METER_CSS, /\.wm-info-btn:focus-visible\{[^}]*outline:2px solid var\(--wm-action\)/)
})

test('the meter stylesheet keeps popovers, ring and reduced-motion support', () => {
  assert.match(T.METER_CSS, /wm-info-pop/)
  assert.match(T.METER_CSS, /wm-info-pop-wide/)
  assert.match(T.METER_CSS, /wm-ring-value/)
  assert.match(T.METER_CSS, /wm-mix-fill/)
  assert.match(T.METER_CSS, /prefers-reduced-motion/)
  assert.match(T.METER_CSS, /wm-stale/)
})

test('the pane root class cannot collide with the analytics cache bar', () => {
  // .wm-meter is the analytics cache bar; the pane stylesheet is global
  // while the pane is mounted, so it must not style that class.
  assert.match(T.METER_CSS, /\.wm-pane\{/)
  assert.doesNotMatch(T.METER_CSS, /\.wm-meter[\s{]/)
})

test('every English string has a Chinese translation', () => {
  for (const key of Object.keys(en)) {
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
  }
})

test('every economics string exists in English and Chinese', () => {
  const keys = ['econTitle', 'econIntro', 'econMonthlySubs', 'econSubsSmall', 'econUsageLabel',
    'econNoPricedUsage', 'econTheoreticalPrice', 'econDiffLabel', 'econDiffHint', 'econGroupsTitle',
    'econNoComparison', 'econGroupWindowFees', 'econGroupUsage', 'econGroupDifference', 'econGroupSeeAttention',
    'econGroupFeeScope', 'econVerdictPartialBoth', 'econVerdictPartialFees', 'econVerdictPartialUsage',
    'econVerdictSeeAttention', 'econVerdictTheoretical', 'econVerdictIndicative',
    'econVerdictUnattributed',
    'econWorthAhead', 'econWorthBehind', 'econWorthEven',
    'econBlockCallFailed', 'econBlockGenericShort', 'econBlockerLogTitle', 'econBlockerLogIntro',
    'econAccountsTitle', 'econColAccount', 'econColMembership',
    'econColMonthly', 'econColDifference', 'econColCoverage', 'econTrendTitle', 'econTrendMoreTitle', 'econOthersTitle',
    'econNoPricedUsageShort', 'econApiUsageMoney', 'econOutsideTitle', 'econUnknownRoutes',
    'econUnattributedLine', 'econAmbiguousLine', 'econFxTitle', 'econFxHint', 'econReading',
    'econStatusOk', 'econStatusPartial', 'econStatusUnavailable', 'econNoUsage', 'econNoPrice',
    'econCoverageUnknown', 'econFullyPriced', 'econNearlyAllPriced', 'econPricedPct', 'econSpanWindow', 'econSpanDays',
    'econPerMonth', 'econApiUsage', 'econFeesInWindow', 'econConvertedAt', 'econNoFee',
    'econPeriodAbbr', 'econFeeDeclared', 'econFeeCustom', 'econFeeCatalogue', 'econDue',
    'econRenewalUnknown', 'econUsageDetail', 'econNoPlan', 'econInWindow', 'econTrendEmpty',
    'econFlagProgress', 'econFlagRecording', 'econFlagPricing', 'econFlagAttribution', 'econNoFees', 'econTrendUsage',
    'econTrendAria', 'econTrendFeeTitle', 'econTrendUsageTitle', 'econOverviewLabel',
    'econOverviewError', 'econOverviewReading', 'econOverviewNone', 'econOverviewSmall',
    'econOverviewTheoretical', 'econOverviewIndicative', 'econOverviewSeeCosts',
    'fxReading', 'fxRetry', 'fxRateLine', 'fxRemove', 'fxEmpty', 'fxCurrency', 'fxUsdPlaceholder',
    'fxUsdUnit', 'fxRateDate', 'fxSourcePlaceholder', 'fxRateSource', 'fxAdd', 'fxSave', 'fxSaving',
    'fxStaged', 'fxSaved', 'fxReadError', 'fxErrConflict', 'fxErrSession', 'fxErrUnavailable',
    'fxErrRejected', 'fxErrSave']
  for (const key of keys) {
    assert.ok(en[key] !== undefined && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
  }
  // The English composites keep their exact pre-localisation wording.
  assert.equal(en.econSubsSmall('$38.77', 'in the last 30 days', 2, 'Complete'),
    '$38.77 in the last 30 days · 2 subscription(s) · Complete')
  assert.equal(en.econGroupWindowFees('USD 19.37'), 'USD 19.37 fees in window')
  assert.equal(en.econGroupUsage('$2.00'), '$2.00 usage')
  assert.equal(en.econGroupDifference('−$17.37'), '−$17.37 difference')
  assert.equal(en.econGroupSeeAttention(1), '1 issue needs attention — see above')
  assert.equal(en.econGroupSeeAttention(3), '3 issues need attention — see above')
  assert.equal(en.econGroupFeeScope(1, 4, 2, 1),
    'Known window fees from 1 of 4 subscriptions · 2 fees unknown, 1 lacks fee history')
  assert.equal(en.econGroupFeeScope(2, 3, 1, 0), 'Known window fees from 2 of 3 subscriptions · 1 fee unknown')
  assert.equal(en.econGroupFeeScope(2, 3, 0, 1), 'Known window fees from 2 of 3 subscriptions · 1 lacks fee history')
  assert.equal(en.econVerdictPartialBoth('USD 19.37', '$5.00'),
    'Partial evidence: USD 19.37 in known fees vs $5.00 of attributed usage — the full comparison is unavailable.')
  assert.equal(en.econVerdictPartialFees('GBP 20.00'),
    'Partial evidence: GBP 20.00 in known fees — the full comparison is unavailable.')
  assert.equal(en.econVerdictPartialUsage('$5.00'),
    'Partial evidence: $5.00 of attributed usage — the full comparison is unavailable.')
  assert.equal(en.econWorthAhead('$23.00', 'USD 19.37'),
    '$23.00 of API-equivalent usage attributed to memberships, against USD 19.37 in fees — the comparison favours membership this window. Estimated value, not cash saved.')
  assert.equal(en.econWorthBehind('$2.00', 'USD 19.37', '$17.37'),
    '$2.00 of API-equivalent usage attributed to memberships, against USD 19.37 in fees — fees exceed usage value by $17.37 this window. Estimated value, not cash saved.')
  assert.equal(en.econWorthEven('$20.00', 'USD 20.00'),
    '$20.00 of API-equivalent usage attributed to memberships, against USD 20.00 in fees — usage value matches fees this window. Estimated value, not cash saved.')
  assert.equal(en.econSpanDays(1), 'in the last 1 day')
  assert.equal(en.econSpanDays(30), 'in the last 30 days')
  assert.equal(en.econPeriodAbbr('month'), 'mo')
  assert.equal(en.econPeriodAbbr('year'), 'yr')
  assert.equal(en.econPeriodAbbr(undefined), undefined)
  assert.equal(en.econUnattributedLine('—', 'mystery', 'note.'), 'Unattributed: — on mystery. note.')
  assert.match(en.econIntro, /not cash saved/)
  assert.match(en.econDiffHint, /Not cash saved/)
  // The Chinese composites interpolate every argument.
  assert.match(zh.econSubsSmall('$38.77', '过去 30 天内', 2, '完成'), /2 个订阅/)
  assert.match(zh.econGroupWindowFees('USD 19.37'), /窗口内费用/)
  assert.match(zh.econGroupUsage('$2.00'), /用量/)
  assert.match(zh.econGroupDifference('−$17.37'), /差值/)
  assert.match(zh.econGroupSeeAttention(2), /见上文/)
  assert.equal(zh.econGroupFeeScope(2, 3, 1, 0), '3 个订阅中窗口内费用已知 2 个 · 1 项费用未知')
  assert.equal(zh.econGroupFeeScope(1, 4, 2, 1), '4 个订阅中窗口内费用已知 1 个 · 2 项费用未知，1 项缺费用历史')
  assert.match(zh.econVerdictPartialBoth('USD 19.37', '$5.00'), /完整比较不可用/)
  assert.match(zh.econVerdictPartialFees('GBP 20.00'), /已知费用 GBP 20\.00/)
  assert.match(zh.econVerdictPartialUsage('$5.00'), /归属用量 \$5\.00/)
  assert.match(zh.econWorthAhead('$23.00', 'USD 19.37'), /对会员有利/)
  assert.match(zh.econWorthBehind('$2.00', 'USD 19.37', '$17.37'), /费用超出用量价值 \$17\.37/)
  assert.match(zh.econWorthEven('$20.00', 'USD 20.00'), /用量价值与费用持平/)
  assert.equal(zh.econSpanDays(30), '过去 30 天内')
  assert.equal(zh.econPerMonth('$20.00'), '$20.00/月')
  assert.match(zh.econTrendAria('2026-10', '$20.00', '$2.00', '−$18.00'), /差值/)
  assert.match(zh.econIntro, /不是实际节省的现金/)
})

test('every allowance-weather string exists in English and Chinese', () => {
  const keys = ['wxTitle', 'wxAhead', 'wxOnTrack', 'wxBehind', 'wxExhausted', 'wxUnknown',
    'wxDaysLeft', 'wxElapsed', 'wxNoCycle', 'wxProviderShare', 'wxStaleReading',
    'wxProviderReset', 'wxManualMark', 'wxAllowance', 'wxCredits', 'wxPercentLimit',
    'wxLimitUnknown', 'wxUsedOf', 'wxObservedSpend', 'wxLowerBound', 'wxPace',
    'wxProjection', 'wxNoForecast', 'wxDetails', 'wxUnavailable', 'wxStale']
  for (const key of keys) {
    assert.ok(en[key] !== undefined && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
  }
  // The English composites keep their exact wording.
  assert.equal(en.wxDaysLeft(1), '1 day left in cycle')
  assert.equal(en.wxDaysLeft(12), '12 days left in cycle')
  assert.equal(en.wxUsedOf('$6.00', '$10.00'), '$6.00 of $10.00 used')
  assert.equal(en.wxProjection('2026-11-20'), 'At this pace, exhausted around 2026-11-20')
  // The Chinese composites interpolate every argument.
  assert.match(zh.wxDaysLeft(12), /12/)
  assert.match(zh.wxUsedOf('$6.00', '$10.00'), /\/ /)
  assert.match(zh.wxProjection('2026-11-20'), /2026-11-20/)
})

test('every membership string exists in English and Chinese', () => {
  const keys = Object.keys(en).filter(key => key.startsWith('mem'))
  assert.ok(keys.length > 100, `expected the mem family, found ${keys.length}`)
  for (const key of keys) {
    assert.ok(en[key] !== undefined && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
    if (typeof en[key] === 'string') {
      assert.match(en[key], /[A-Za-z]/, `${key} is English in en`)
      assert.match(zh[key], /[぀-ヿ㐀-䶿一-鿿豈-﫿]/u, `${key} is translated in zh`)
    }
  }
  const zhOnly = Object.keys(zh).filter(key => key.startsWith('mem') && !(key in en))
  assert.deepEqual(zhOnly, [])
  // The native-UAT findings, verbatim in both languages.
  assert.equal(en.memDiscover, 'Discover accounts')
  assert.equal(zh.memDiscover, '发现账户')
  assert.equal(en.memAccounts, 'Accounts')
  assert.equal(zh.memAccounts, '账户')
  assert.equal(en.memEditFee, 'Edit fee')
  assert.equal(zh.memEditFee, '修改费用')
  // Review corrections: period-neutral renewal day, defined (not remaining) allowance.
  assert.equal(zh.memRenewsDay, '续费日')
  assert.equal(zh.memWindowCredits, '额度数量（可选）')
})

test('whole-account exhaustion labels translate at display time', () => {
  const translator = language => (key, ...args) => {
    const entry = T.I18N[language][key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  const accountMark = { id: 'account', label: 'Account', scope: 'account',
    used_percent: 100, used_percent_from: 'manual', state: 'manual',
    basis: ['manual'], source: 'you',
    manual: { scope: { kind: 'account', id: 'account' }, status: 'active' } }
  const marked = {
    quota: { windows: [
      accountMark,
      { id: 'win-1', label: 'Nightly', scope: 'account', used_percent: 24,
        state: 'live', basis: ['provider_reported'] },
    ] },
    manual_exhaustions: [{ id: 'manual-1',
      scope: { kind: 'account', id: 'account', label: 'Account' } }],
  }
  const enRows = T.quotaRows(marked, Date.now(), translator('en'))
  const zhRows = T.quotaRows(marked, Date.now(), translator('zh'))
  assert.equal(enRows[0].label, 'Account')
  assert.equal(zhRows[0].label, '账户')
  assert.equal(enRows[0].accountMark, true)
  assert.equal(enRows[1].accountMark, false)
  // Window rows keep their stored provider labels in both languages.
  assert.equal(enRows[1].label, 'Nightly')
  assert.equal(zhRows[1].label, 'Nightly')
  // A label persisted in the other language never leaks through a switch.
  const legacyZh = { ...marked,
    quota: { windows: [{ ...accountMark, label: '账户' }] } }
  assert.equal(T.quotaRows(legacyZh, Date.now(), translator('en'))[0].label, 'Account')
  // A provider window keeps its own label even if its ID is account.
  const providerAccount = { id: 'account', label: 'Provider Account', scope: 'account',
    used_percent: 10, state: 'live', basis: ['provider_reported'], source: 'native' }
  const rows = T.quotaRows({ ...marked, quota: { windows: [providerAccount] } },
    Date.now(), translator('zh'))
  assert.equal(rows[0].label, 'Provider Account')
  assert.equal(rows[0].accountMark, false)
  // Without a translator the legacy neutral label renders as before.
  assert.equal(T.quotaRows(marked)[0].label, 'Account')
})

test('membership helpers follow the chosen language', () => {
  const translator = language => (key, ...args) => {
    const entry = T.I18N[language][key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  const enT = translator('en')
  const zhT = translator('zh')
  const declared = { basis: 'declared', effective: { amount: 17, currency: 'GBP', period: 'month' },
    published: { amount: 20, currency: 'USD' }, currency_comparable: true }
  assert.equal(T.feeLabel(declared, enT), 'Your price: GBP 17.00/mo (catalogue USD 20.00)')
  assert.equal(T.feeLabel(declared, zhT), '你的价格：GBP 17.00/月（目录 USD 20.00）')
  assert.equal(T.feeLabel({ basis: 'catalogue', effective: { amount: 20, currency: 'USD', period: 'month' } }, zhT),
    '目录价：USD 20.00/月')
  assert.equal(T.feeLabel({ basis: 'api_only', effective: {} }, zhT), '按量 API · 无固定会员费')
  const rows = T.quotaRows({ quota: { windows: [
    { id: 'w', label: 'Weekly', used_percent: 24, state: 'live', basis: ['provider_reported'] },
  ] } }, Date.now(), zhT)
  assert.equal(rows[0].reading, '已用 24%')
  assert.equal(rows[0].source, '供应商')
  assert.equal(rows[0].stateLabel, '实时')
  assert.equal(T.feesLabel({ byCurrencyPeriod: { 'USD/month': 20 } }, zhT), 'USD 20.00/月')
  assert.equal(T.planOptionLabel({ name: 'Plus', price: { amount: 20, currency: 'USD', period: 'month' },
    verification: { status: 'verified' } }, zhT), 'Plus — USD 20.00/月')
  assert.match(T.planOptionLabel({ name: 'Teams', price: { amount: 30, currency: 'USD' },
    verification: { status: 'provisional' } }, zhT), /暂定/)
  assert.match(T.membershipErrorText(new Error('409 conflict'), 'write', zhT), /重新加载/)
  assert.match(T.feeDraftErrors({ amount: '', currency: 'USD', period: 'month', anchor_day: 1 }, zhT).join(' '),
    /金额/)
  assert.deepEqual(T.feeReasons({ vocabulary: { override_reasons: ['discount', 'other'] } }, zhT),
    [['discount', '折扣'], ['other', '其他']])
  // Unknown future reasons still fall back to the raw value.
  assert.deepEqual(T.feeReasons({ vocabulary: { override_reasons: ['time_travel'] } }, zhT),
    [['time_travel', 'time_travel']])
})

test('membership helpers default to the legacy English wording', () => {
  // No translator: the exact strings the pane rendered before localisation.
  assert.equal(T.feeLabel({ basis: 'catalogue', effective: { amount: 20, currency: 'USD', period: 'month' } }),
    'Catalogue: USD 20.00/mo')
  assert.equal(T.planOptionLabel({ name: 'Plus', price: { amount: 20, currency: 'USD' },
    verification: { status: 'verified' } }), 'Plus — USD 20.00/month')
  assert.equal(T.feesLabel({ byCurrencyPeriod: { 'USD/month': 20 } }), 'USD 20.00/mo')
  assert.equal(T.quotaRows({ quota: { windows: [{ id: 'w', used_percent: 24 }] } })[0].reading, '24% used')
  assert.match(T.membershipErrorText(new Error('409 conflict'), 'write'), /changed since you loaded it/)
})

test('every digest string exists in English and Chinese', () => {
  const keys = ['reportsTitle', 'rpSummary', 'rpPeriod', 'rpActions', 'rpDays7', 'rpDays30',
    'rpGenerate', 'rpGenerating', 'rpCopy', 'rpCopied', 'rpSave', 'rpDownloadRequested',
    'rpSaveFallback', 'rpFailed', 'rpDownloadFailed', 'rpError', 'rpRetry',
    'rpEmpty', 'rpStale', 'rpAllowanceDetails', 'rpOpenMemberships', 'rpOpenBillingRules']
  for (const key of keys) {
    assert.ok(en[key] !== undefined && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
  }
  assert.equal(en.reportsTitle, 'Reports')
  assert.match(zh.reportsTitle, /报告/)
  assert.match(zh.rpSaveFallback, /剪贴板/)
})

test('every PR28 generated-content key exists in English and Chinese', () => {
  const keys = ['newsImpactNoUsage', 'newsImpactNoRates',
    'newsSumNewProvider', 'newsSumNewModel', 'newsSumPriceChange',
    'newsVerbReduced', 'newsVerbChanged', 'newsSumNewPlan', 'newsSumPlanChange',
    'newsPlanFeeBit', 'newsPlanTermsChanged',
    'newsPlanChangedBit', 'newsPlanAddedBit', 'newsPlanRemovedBit',
    'newsEmptyUnsupported', 'newsHiddenUnsupported',
    'newsSumNewProviderFeed', 'newsSumNewModelFeed', 'newsSumPriceChangeFeed',
    'newsCondListingAccounts', 'newsCondTiersChanged', 'newsCondListingAnyAccount',
    'ovNoteWindow', 'ovNoteOptions', 'ovNotePrices', 'ovNoteErrors', 'ovNoteCache',
    'ovNoteFallback', 'ovNoteEconomics', 'ovNoteBilling', 'ovNotePrevious', 'ovNoteGap',
    'ovGapCallFailed', 'ovGapUsageMissing', 'ovGapCacheProvenance', 'ovGapRateUnavailable',
    'ovGapMissingBaseRate', 'ovGapMissingCacheRead', 'ovGapMissingCacheWrite',
    'ovGapMissingCacheRate', 'ovUnpricedFixableDetail',
    'usagePricingPartialCalls',
    'econHeadNoFees', 'econHeadUnpriced', 'econHeadIncomparable', 'econHeadPartial',
    'econHeadOk', 'econHeadFxError', 'econHeadTheoretical', 'econHeadFxAged',
    'econHeadUnattributed',
    'econGroupUnknownCurrency', 'econGroupUnpriced', 'econGroupNoFx', 'econGroupFxAged',
    'econGroupMissing', 'econGroupPartial',
    'econUnattributed', 'econAmbiguous',
    'econExplApiOnly', 'econExplPrepaid', 'econExplUnconfirmed']
  for (const key of keys) {
    assert.ok(en[key] !== undefined && en[key] !== key, `en has ${key}`)
    assert.ok(zh[key] !== undefined && zh[key] !== key, `zh has ${key}`)
    assert.equal(typeof zh[key], typeof en[key], `${key} has the same shape`)
  }
  for (const map of [T.NEWS_CONDITION_KEYS, T.NEWS_IMPACT_REASON_KEYS, T.NEWS_PLAN_FIELD_KEYS,
      T.ANALYTICS_NOTE_KEYS, T.OV_GAP_REASON_KEYS, T.ECON_NOTE_KEYS, T.ECON_EXPLANATION_KEYS]) {
    for (const key of Object.values(map)) {
      assert.ok(en[key] !== undefined, `en has mapped ${key}`)
      assert.ok(zh[key] !== undefined, `zh has mapped ${key}`)
    }
  }
  // Catalogue-supplied plan notes have no catalogue: the raw note is the fallback.
  assert.equal(T.econExplanationText({ arrangement: 'subscription', explanation: 'Catalogue note stays English.' },
    (key, ...args) => zh[key] ?? key), 'Catalogue note stays English.')
})

test('seat billing explanations cover English and Simplified Chinese', () => {
  assert.match(en.memSeatTotal('$125.00', 'mo', 3, '$375.00'), /\$125\.00 per seat\/mo × 3 = \$375\.00/)
  assert.match(zh.memSeatTotal('$125.00', '月', 3, '$375.00'), /每席.*125.*3.*375/)
  assert.match(en.memSeatClear, /positive whole number/)
  assert.match(zh.memSeatClear, /正整数/)
  assert.match(zh.memSeatMinimum(2), /2/)
})

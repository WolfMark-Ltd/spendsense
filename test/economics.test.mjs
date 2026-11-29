// Run: node --test --test-force-exit test/*.test.mjs
//
// Subscription economics helper regressions through the same stub loader the
// other suites use (no React needed). Rendered-section tests live in
// test/economics-render.test.mjs, which must stay a separate file: tests
// registered after the harness's late top-level await are silently dropped
// by the runner when both loaders share one module.
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { pathToFileURL } from 'node:url'

// --- part 1: stub loader for the pure helpers ------------------------------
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
const stubBody = src
  .replace(/import \{[^}]*\} from '@hermes\/plugin-sdk'\n/, stub)
  .replace(/import \{[^}]*\} from 'react'\n/, '')
  .replace(/import \{ jsx, jsxs \} from 'react\/jsx-runtime'\n/, '')
globalThis.window = { location: { hash: '' }, addEventListener() {}, removeEventListener() {} }
const stubDir = mkdtempSync(join(process.env.TMPDIR || tmpdir(), 'tcm-econ-'))
const stubFile = join(stubDir, 'plugin.mjs')
writeFileSync(stubFile, stubBody)
const S = (await import(pathToFileURL(stubFile).href)).__test
const en = (key, ...args) => {
  const entry = S.I18N.en[key]
  return typeof entry === 'function' ? entry(...args) : entry ?? key
}
const zh = (key, ...args) => {
  const entry = S.I18N.zh[key]
  return typeof entry === 'function' ? entry(...args) : entry ?? key
}

test('fmtDay renders renewal dates as UTC calendar days', () => {
  assert.equal(S.fmtDay('2027-01-15T00:00:00Z'), '2027-01-15')
  assert.equal(S.fmtDay('not a date'), '—')
  assert.equal(S.fmtDay(null), '—')
})

test('econStatusLabel covers every backend status', () => {
  assert.equal(S.econStatusLabel(en, 'ok'), 'Complete')
  assert.equal(S.econStatusLabel(en, 'partial'), 'Partial')
  assert.equal(S.econStatusLabel(en, 'unavailable'), 'Unavailable')
  assert.equal(S.econStatusLabel(en, 'bogus'), 'Unavailable')
})

test('econCoverageLabel never reports unknown pricing as priced', () => {
  assert.equal(S.econCoverageLabel(en, null), 'No usage observed')
  assert.equal(S.econCoverageLabel(en, { tokens: 0, list_usd: 0 }), 'No usage observed')
  assert.equal(S.econCoverageLabel(en, { tokens: 10, list_usd: null }), 'No published price')
  assert.equal(S.econCoverageLabel(en, { tokens: 10, list_usd: 1, coverage: null }), 'Coverage unknown')
  assert.equal(S.econCoverageLabel(en, { tokens: 10, list_usd: 1, coverage: 1 }), 'Coverage unknown')
  assert.equal(S.econCoverageLabel(en, { tokens: 10, list_usd: 1, coverage: 0.5 }), '50% priced')
})

test('econCoverageLabel withholds fully priced on rounded 100% coverage', () => {
  // 3M priced + 1 unpriced token rounds coverage to 1.0; the label must
  // not contradict the partial backend status shown in the same cell.
  assert.equal(S.econCoverageLabel(en,
    { tokens: 3000001, list_usd: 6, coverage: 1, unpriced_tokens: 1, unpriced_calls: 0 }), 'Nearly all priced')
  assert.equal(S.econCoverageLabel(en,
    { tokens: 3000000, list_usd: 6, coverage: 1, unpriced_tokens: 0, unpriced_calls: 0 }), 'Fully priced')
  assert.equal(S.econCoverageLabel(en,
    { tokens: 3000000, list_usd: 6, coverage: 1, unpriced_tokens: 0, unpriced_calls: undefined }), 'Coverage unknown')
  assert.equal(S.econCoverageLabel(en,
    { tokens: 3000000, list_usd: 6, coverage: 1, unpriced_tokens: 0, unpriced_calls: 1 }), 'Nearly all priced')
  assert.equal(S.econCoverageLabel(en,
    { tokens: 3000000, list_usd: 6, coverage: 1.01, unpriced_tokens: 0, unpriced_calls: 0 }), 'Coverage unknown')
  // Whole-percent rounding reaches 100% well before the ratio does.
  assert.equal(S.econCoverageLabel(en,
    { tokens: 1000, list_usd: 2, coverage: 0.9995, unpriced_tokens: 1, unpriced_calls: 0 }), 'Nearly all priced')
  assert.equal(S.econCoverageLabel(zh,
    { tokens: 3000001, list_usd: 6, coverage: 1, unpriced_tokens: 1, unpriced_calls: 0 }), '几乎全部定价')
})

test('econFeeLines keeps one line per currency', () => {
  assert.deepEqual(S.econFeeLines(en, []), ['—'])
  assert.deepEqual(S.econFeeLines(en, null), ['—'])
  assert.deepEqual(S.econFeeLines(en, [
    { amount: 20, currency: 'USD' }, { amount: 4.25, currency: 'GBP' }
  ]), ['USD 20.00/mo', 'GBP 4.25/mo'])
})

test('economics fee lines localise unknown currency disclosures', () => {
  assert.match(S.econFeeLines(zh, [{ amount: 12, currency: 'XYZ' }])[0], /币种未知 12\.00/)
})

test('fxWrite posts the whole document and surfaces the server sentence', async () => {
  const calls = []
  const transport = async (path, opts) => {
    calls.push({ path, ...opts })
    return { ok: true, rates: opts.body.rates }
  }
  const rates = [{ currency: 'GBP', usd_per_unit: 1.25, as_of: '2026-10-31', source: 'Example' }]
  const result = await S.fxWrite(rates, 'rev-1', transport)
  assert.equal(calls[0].path, '/membership/fx?if_rev=rev-1')
  assert.equal(calls[0].method, 'PUT')
  assert.deepEqual(calls[0].body, { rates })
  assert.deepEqual(result.rates, rates)
  await assert.rejects(S.fxWrite(rates, 'rev-1', async () => ({ ok: false, detail: 'bad rate' })), /bad rate/)
  await assert.rejects(S.fxWrite(rates, null, null), /bridge/)
  // A missing revision still sends the parameter (empty): first saves on an
  // empty document need no revision, existing documents 409 without one.
  await S.fxWrite(rates, null, transport)
  assert.equal(calls[1].path, '/membership/fx?if_rev=')
})

test('fxErrorMessage keeps validation detail and translates transport states', () => {
  assert.match(S.fxErrorMessage(en, new Error('unsupported currency: XX')), /unsupported currency/)
  assert.match(S.fxErrorMessage(en, new Error('404 not found')), /not available in the running backend/)
  assert.match(S.fxErrorMessage(en, new Error('401 expired')), /expired/)
  assert.match(S.fxErrorMessage(en, new Error('conflict 409')), /changed since you loaded/)
})

test('fxErrorMessage hides transport failures behind the generic sentence', () => {
  const generic = 'The rates could not be saved. Please retry; if it persists, check the backend log.'
  assert.equal(S.fxErrorMessage(en, new Error('request failed with status 500')), generic)
  assert.equal(S.fxErrorMessage(en, new Error('500 Internal Server Error: pool exhausted')), generic)
  assert.equal(S.fxErrorMessage(en, new Error('request timed out after 30000ms')), generic)
  assert.equal(S.fxErrorMessage(en, new Error('fetch failed: connection refused')), generic)
  assert.equal(S.fxErrorMessage(en, new Error('')), generic)
  assert.equal(S.fxErrorMessage(en, null), generic)
  // The server's plain validation detail still passes through.
  assert.match(S.fxErrorMessage(en, new Error('422: usd_per_unit must be a positive number')),
    /usd_per_unit must be a positive number/)
  assert.doesNotMatch(S.fxErrorMessage(en, new Error('422: usd_per_unit must be a positive number')), /422/)
  // A 422 transport message with no colon fails closed instead of leaking.
  const rejected = 'The rates were rejected. Check each rate and retry.'
  assert.equal(S.fxErrorMessage(en, new Error('request failed with status 422')), rejected)
  assert.equal(S.fxErrorMessage(en, new Error('422')), rejected)
  assert.equal(S.fxErrorMessage(en, new Error('validation error: failed with status 422')), rejected)
})

test('fxErrorMessage only treats 400-599 as statuses', () => {
  // Ordinary numbers in validation detail stay visible.
  assert.match(S.fxErrorMessage(en, new Error('422: name must be under 255 characters')),
    /name must be under 255 characters/)
  assert.match(S.fxErrorMessage(en, new Error('422: rate has 100 days of history')), /100 days/)
  // But genuine 4xx/5xx statuses still fail closed.
  const rejected = 'The rates were rejected. Check each rate and retry.'
  const generic = 'The rates could not be saved. Please retry; if it persists, check the backend log.'
  assert.equal(S.fxErrorMessage(en, new Error('request failed with status 503')), generic)
  assert.match(S.fxErrorMessage(en, new Error('503: fx_write_uncertain: reload saved rates')),
    /may have been saved.*Reload saved rates/)
  assert.equal(S.fxErrorMessage(en, new Error('validation error: upstream returned 500')), rejected)
})

test('econWindowLines keeps one expenditure line per currency', () => {
  assert.deepEqual(S.econWindowLines([]), ['—'])
  assert.deepEqual(S.econWindowLines(null), ['—'])
  assert.deepEqual(S.econWindowLines([
    { amount: 19.37, currency: 'USD' }, { amount: 4.19, currency: 'GBP' }
  ]), ['USD 19.37', 'GBP 4.19'])
})

test('economics window lines use the current translator for unknown currencies', () => {
  assert.match(S.econWindowLines([{ amount: 9, currency: 'XYZ' }], [], zh)[0], /币种未知 9\.00/)
})

test('windowSpanLabel describes the reporting window', () => {
  assert.equal(S.windowSpanLabel(en, 30), 'in the last 30 days')
  assert.equal(S.windowSpanLabel(en, 29.5), 'in the last 30 days')
  assert.equal(S.windowSpanLabel(en, 7), 'in the last 7 days')
  assert.equal(S.windowSpanLabel(en, 1), 'in the last 1 day')
  assert.equal(S.windowSpanLabel(en, null), 'in the reporting window')
  assert.equal(S.windowSpanLabel(en, 0), 'in the reporting window')
  assert.equal(S.windowSpanLabel(en, 'bogus'), 'in the reporting window')
})

test('economics and fx queries are keyed by connection identity', () => {
  assert.deepEqual(S.economicsQuery('id-1').queryKey[1], 'economics-summary')
  assert.deepEqual(S.fxQuery('id-1').queryKey[1], 'fx-rates')
  assert.equal(S.economicsQuery('id-1').staleTime, 30_000)
})

// --- PR28: economics note_codes ------------------------------------------------
test('economics notes render backend-identical English from codes', () => {
  const cases = [
    [[{ code: 'econ_head_no_fees', params: {} }],
     ['No subscription has a known fee; declare fees in Memberships.']],
    [[{ code: 'econ_head_unpriced', params: { count: 2 } }],
     ['2 subscription(s) have no fee; the headline cannot be compared.']],
    [[{ code: 'econ_head_incomparable', params: {} }],
     ['At least one subscription cannot be compared (missing price, coverage or FX rate); see the rows.']],
    [[{ code: 'econ_head_partial', params: {} }],
     ['Estimated value comparison; at least one input is partial.']],
    [[{ code: 'econ_head_ok', params: {} }],
     ['Estimated value comparison of recorded usage against fees.']],
    [[{ code: 'econ_head_fx_error', params: { error: 'boom' } }],
     ['FX rates could not be read (boom); no conversion applied.']],
    [[{ code: 'econ_group_unknown_currency', params: {} }], ['Fee currency is unknown.']],
    [[{ code: 'econ_group_unpriced', params: { count: 1 } }],
     ['1 subscription(s) have no fee; the group cannot be compared.']],
    [[{ code: 'econ_group_no_fx', params: { currency: 'EUR' } }],
     ['Fees are in EUR with no FX rate; add a dated rate to compare against USD-valued usage.']],
    [[{ code: 'econ_group_missing', params: {} }], ['Usage or fees are missing for this group.']],
    [[{ code: 'econ_group_partial', params: {} }],
     ['At least one account comparison is partial; see the rows.']],
    [[{ code: 'econ_head_theoretical', params: { accounts: ['a'] } }],
     ['A paid subscription shows no observed usage while unattributed usage exists; the comparison is theoretical on observed usage, not a verdict on value.']],
    [[{ code: 'econ_head_fx_aged', params: { currencies: ['GBP'], max_age_days: 30 } }],
     ['The GBP rate is over 30 days old; the converted comparison is indicative, not a definitive verdict.']],
    [[{ code: 'econ_group_fx_aged', params: { currency: 'GBP', age_days: 60 } }],
     ['The GBP rate is 60 days old; the converted figure is indicative, not a definitive verdict.']],
    [[{ code: 'econ_head_unattributed',
        params: { unattributed_tokens: 10, ambiguous_tokens: 0 } }],
     ['Unattributed or ambiguous usage exists; the comparison covers attributed usage only and stays theoretical until it is attributed.']],
  ]
  for (const [codes, notes] of cases) {
    assert.deepEqual(S.econNotesText(notes, codes, en), notes, codes[0].code)
  }
})

test('economics notes translate to Chinese and fall back per entry', () => {
  const notes = ['Fee currency is unknown.', 'custom note kept']
  const codes = [{ code: 'econ_group_unknown_currency', params: {} }, { code: 'econ_future', params: {} }]
  const out = S.econNotesText(notes, codes, zh)
  assert.equal(out[0], '费用币种未知。')
  assert.equal(out[1], 'custom note kept')
  assert.deepEqual(S.econNotesText(notes, null, zh), notes)
  assert.equal(S.econNoteText({ code: 'econ_group_no_fx', params: {} }, notes[1], en), notes[1])
  // The F116/F117 warnings translate; unmapped params still fall back.
  assert.equal(S.econNoteText({ code: 'econ_head_theoretical', params: {} }, 'fallback', zh),
    zh('econHeadTheoretical'))
  assert.equal(S.econNoteText(
    { code: 'econ_head_fx_aged', params: { currencies: ['GBP'], max_age_days: 30 } }, 'fallback', zh),
    zh('econHeadFxAged', 'GBP', 30))
  assert.equal(S.econNoteText(
    { code: 'econ_group_fx_aged', params: { currency: 'GBP', age_days: 60 } }, 'fallback', zh),
    zh('econGroupFxAged', 'GBP', 60))
  assert.equal(S.econNoteText({ code: 'econ_head_fx_aged', params: {} }, notes[1], en), notes[1])
  assert.equal(S.econNoteText({ code: 'econ_head_unattributed', params: {} }, 'fallback', zh),
    zh('econHeadUnattributed'))
})

test('attribution notes and arrangement explanations render from stable keys', () => {
  assert.equal(S.econSingularNoteText(
    { note: 'Usage on routes no account claims. Attribute it by confirming the route\'s account in Memberships.',
      note_code: 'econ_unattributed' }, en),
    'Usage on routes no account claims. Attribute it by confirming the route\'s account in Memberships.')
  assert.ok(S.econSingularNoteText({ note: 'x', note_code: 'econ_ambiguous' }, zh).includes('多个帐户'))
  assert.equal(S.econSingularNoteText({ note: 'kept' }, en), 'kept')
  assert.equal(S.econExplanationText(
    { arrangement: 'api_only', explanation: 'API Only: pay-as-you-go usage with no subscription to compare against.' }, en),
    'API Only: pay-as-you-go usage with no subscription to compare against.')
  assert.ok(S.econExplanationText({ arrangement: 'prepaid', explanation: 'x' }, zh).includes('预付额度'))
  assert.ok(S.econExplanationText({ arrangement: 'unconfirmed', explanation: 'x' }, zh).includes('未确认'))
  assert.equal(S.econExplanationText({ arrangement: 'whatever', explanation: 'kept' }, en), 'kept')
})

// --- WP19: Costs attention classification --------------------------------------
test('costsBlockerCategory separates fixable, historical and unavailable causes', () => {
  // "Needs attention" carries only what the user can resolve themselves.
  // Usage-evidence gaps count: their sentence names the affected calls to
  // review in Usage, where a misconfigured route or missing evidence shows.
  for (const code of ['subscription_fee_missing', 'dated_fx_rate_missing',
    'window_fee_history_missing', 'window_fee_allocation_unavailable',
    'provider_unidentified', 'provider_not_recorded', 'model_unidentified',
    'usage_price_incomplete', 'usage_unknown', 'usage_missing',
    'historical_ownership_billing_rule_incomplete']) {
    assert.equal(S.costsBlockerCategory(code), 'fix', code)
  }
  // Pricing-source gaps are context, not fixes: the catalogue and the
  // provider's own snapshot decide them, and the user cannot configure either.
  for (const code of ['missing_base_rate', 'price_evidence_missing',
    'model_not_in_catalogue', 'provider_price_catalogue_missing',
    'provider_not_in_catalogue']) {
    assert.ok(S.COSTS_CONTEXT_CODES.has(code), `${code} is context`)
    assert.notEqual(S.costsBlockerCategory(code), 'fix', `${code} never asks for attention`)
  }
  assert.equal(S.costsBlockerCategory('no_usage_recorded'), 'history')
  assert.equal(S.costsBlockerCategory('insufficient_comparison_history'), 'history')
  for (const code of ['tier_rate_unavailable', 'cache_rate_unavailable', 'missing_cache_rate',
    'missing_cache_read_rate', 'missing_cache_write_rate', 'call_failed', 'future_code', null, undefined]) {
    assert.equal(S.costsBlockerCategory(code), 'unavailable', String(code))
  }
})

test('costsAttentionActionFor offers only actions that can resolve the cause', () => {
  assert.equal(S.costsAttentionActionFor('subscription_fee_missing'), 'memberships')
  assert.equal(S.costsAttentionActionFor('dated_fx_rate_missing'), 'fx')
  assert.equal(S.costsAttentionActionFor('model_unidentified'), 'usage')
  // Usage-evidence gaps route to Usage too: that is where the affected calls
  // and the routes lacking evidence are named.
  for (const code of ['usage_price_incomplete', 'usage_unknown', 'usage_missing']) {
    assert.equal(S.costsAttentionActionFor(code), 'usage', code)
  }
  // Catalogue gaps open the diagnostic log: no destination can add a price
  // source that does not list the route.
  assert.equal(S.costsAttentionActionFor('provider_price_catalogue_missing'), 'log')
  assert.equal(S.costsAttentionActionFor('provider_not_in_catalogue'), 'log')
  assert.equal(S.costsAttentionActionFor('model_not_in_catalogue'), 'log')
  assert.equal(S.costsAttentionActionFor('fx_read_error'), 'retry')
  // History accumulates on its own; catalogue-side rates and unknown codes
  // open the diagnostic log instead of promising a fix.
  assert.equal(S.costsAttentionActionFor('no_usage_recorded'), null)
  assert.equal(S.costsAttentionActionFor('insufficient_comparison_history'), null)
  assert.equal(S.costsAttentionActionFor('missing_cache_read_rate'), 'log')
  assert.equal(S.costsAttentionActionFor('call_failed'), 'log')
  assert.equal(S.costsAttentionActionFor('future_code'), 'log')
})

test('collectCostsBlockers dedupes repeats and groups by cause and currency', () => {
  const groups = [
    { currency: 'GBP', blockers: [
      { account_id: 'a', code: 'dated_fx_rate_missing', currency: 'GBP' },
      { account_id: 'b', code: 'dated_fx_rate_missing', currency: 'GBP' },
      { account_id: 'a', code: 'dated_fx_rate_missing', currency: 'GBP' },
    ] },
    { currency: 'USD', blockers: [{ account_id: 'c', code: 'subscription_fee_missing' }] },
  ]
  const accounts = [
    { account_id: 'c', fee: { currency: 'USD' }, blockers: [{ account_id: 'c', code: 'subscription_fee_missing' }] },
    { account_id: 'd', fee: { currency: 'USD' }, blockers: [{ code: 'mystery_future_code' }] },
  ]
  const out = S.collectCostsBlockers(groups, accounts)
  assert.deepEqual(out, [
    { code: 'dated_fx_rate_missing', currency: 'GBP', accountIds: ['a', 'b'] },
    { code: 'mystery_future_code', currency: 'USD', accountIds: ['d'] },
    { code: 'subscription_fee_missing', currency: 'USD', accountIds: ['c'] },
  ])
  assert.deepEqual(S.collectCostsBlockers(), [])
})

test('collectCostsBlockers merges unknown-currency group and account blockers', () => {
  // Backend shape: the group says "unknown", the account fee says null, and
  // the account blocker carries no account_id of its own.
  const groups = [{ currency: 'unknown',
    blockers: [{ account_id: 'u:one', code: 'subscription_fee_missing' }] }]
  const accounts = [{ account_id: 'u:one', fee: { currency: null },
    blockers: [{ code: 'subscription_fee_missing' }] }]
  assert.deepEqual(S.collectCostsBlockers(groups, accounts), [
    { code: 'subscription_fee_missing', currency: null, accountIds: ['u:one'] },
  ])
})

test('costsUnknownFeeAccounts flags only confirmed subscriptions', () => {
  const account = (arrangement, amount) => ({ id: arrangement, effective_arrangement: arrangement,
    fee: { effective: { amount, currency: 'USD', period: 'month' } } })
  assert.deepEqual(S.costsUnknownFeeAccounts([
    account('subscription', null),
    account('subscription', undefined),
  ]).map(a => a.id), ['subscription', 'subscription'])
  assert.deepEqual(S.costsUnknownFeeAccounts([
    account('subscription', 0),
    account('subscription', 20),
    account('unconfirmed', null),
    account('invalid', null),
    account('mixed', null),
    account('free_tier', null),
    account('api_only', null),
    account('prepaid', null),
    account('included', null),
    account('no_plan', null),
  ]), [], 'zero is a known fee; other arrangements never raise set-your-fee')
  assert.deepEqual(S.costsUnknownFeeAccounts(
    [{ id: 'bare', effective_arrangement: 'subscription' }]).map(a => a.id), ['bare'])
  assert.deepEqual(S.costsUnknownFeeAccounts(), [])
})

test('trendMonthComparable needs a converted fee total and a difference', () => {
  assert.equal(S.trendMonthComparable({ fees_usd: 20, difference_usd: -18 }), true)
  assert.equal(S.trendMonthComparable({ fees_usd: 20, difference_usd: null }), false)
  assert.equal(S.trendMonthComparable({ difference_usd: -18 }), false)
  assert.equal(S.trendMonthComparable(null), false)
})

test('trendWarrantsInline needs two comparable months in one currency', () => {
  const month = (over = {}) => ({ month: '2026-10',
    fees_by_currency: [{ currency: 'USD', amount: 20 }], fees_usd: 20,
    usage_usd: 2, difference_usd: -18, ...over })
  assert.equal(S.trendWarrantsInline({ months: [] }), false)
  assert.equal(S.trendWarrantsInline({ months: [month()] }), false,
    'one comparable period is a breakdown, never a trend')
  assert.equal(S.trendWarrantsInline({ months: [month(), month({ month: '2026-09' })] }), true)
  assert.equal(S.trendWarrantsInline({ months: [month(), month({ month: '2026-09', difference_usd: null })] }), false,
    'a single comparable month beside an honest text row stays collapsed')
  assert.equal(S.trendWarrantsInline({ months: [month(),
    month({ month: '2026-09', fees_by_currency: [{ currency: 'GBP', amount: 4 }] })] }), false,
    'mixed fee currencies are not a consistent measurement basis')
  assert.equal(S.trendWarrantsInline(null), false)
})

test('econGroupFeeScope counts window coverage for incomplete groups', () => {
  assert.equal(S.econGroupFeeScope({ currency: 'USD', fee_complete: true, window_fee_complete: true }), null)
  assert.equal(S.econGroupFeeScope({ currency: 'USD' }), null,
    'a group without completeness evidence claims no partial scope')
  assert.equal(S.econGroupFeeScope(null), null)
  assert.deepEqual(S.econGroupFeeScope({ currency: 'USD', fee_complete: false, window_fee_complete: false,
    window_fee_accounts: 1, unknown_fee_accounts: ['a', 'b'], unallocated_window_accounts: ['c'] }),
    { known: 1, total: 4, unknown: 2, unallocated: 1 })
  assert.deepEqual(S.econGroupFeeScope({ currency: 'USD', fee_complete: true, window_fee_complete: false,
    window_fee_accounts: 2, unknown_fee_accounts: [], unallocated_window_accounts: ['c'] }),
    { known: 2, total: 3, unknown: 0, unallocated: 1 },
    'window-only gaps scope the displayed window figure too')
  assert.deepEqual(S.econGroupFeeScope({ currency: 'USD', fee_complete: false }),
    { known: 0, total: 0, unknown: 0, unallocated: 0 })
})

test('econVerdict explains the membership comparison without claiming cash savings', () => {
  const headline = (over = {}) => ({ status: 'ok', usage_usd: 5, difference_usd: -15,
    fees_window_by_currency: [{ currency: 'USD', amount: 20 }], ...over })
  const lines = ['USD 20.00']
  const ahead = S.econVerdict({ ...headline(), difference_usd: 3, usage_usd: 23 }, lines, en)
  assert.equal(ahead.tone, 'ahead')
  assert.match(ahead.text, /\$23\.00/)
  assert.match(ahead.text, /USD 20\.00/)
  assert.match(ahead.text, /attributed to memberships/)
  assert.match(ahead.text, /not cash saved/)
  assert.doesNotMatch(ahead.text, /saved \$|you saved/i,
    'hypothetical avoided cost is never labelled real cash savings')
  const behind = S.econVerdict(headline(), lines, en)
  assert.equal(behind.tone, 'behind')
  assert.match(behind.text, /exceed .* by \$15\.00/,
    'the gap is the absolute difference, never a negative restatement')
  const partial = S.econVerdict({ ...headline(), status: 'partial', difference_usd: 3, usage_usd: 23 }, lines, en)
  assert.equal(partial.tone, 'partial',
    'a partial headline compares against a lower bound, so direction stays unstated')
  assert.match(partial.text, /USD 20\.00/)
  assert.match(partial.text, /\$23\.00/)
  assert.doesNotMatch(partial.text, /favours|exceed/)
  const even = S.econVerdict({ ...headline(), difference_usd: 0, usage_usd: 20 }, lines, en)
  assert.equal(even.tone, 'even')
  assert.match(even.text, /matches fees/)
  assert.doesNotMatch(even.text, /favours/)
  const both = S.econVerdict({ ...headline(), status: 'unavailable', difference_usd: null }, lines, en)
  assert.equal(both.tone, 'partial')
  assert.match(both.text, /USD 20\.00/)
  assert.match(both.text, /\$5\.00/)
  assert.match(both.text, /unavailable/)
  const feesOnly = S.econVerdict({ ...headline(), status: 'unavailable',
    difference_usd: null, usage_usd: null }, lines, en)
  assert.match(feesOnly.text, /USD 20\.00/)
  assert.doesNotMatch(feesOnly.text, /usage/)
  const usageOnly = S.econVerdict({ ...headline(), status: 'unavailable', difference_usd: null }, ['—'], en)
  assert.equal(usageOnly.text, en('econVerdictPartialUsage', '$5.00'),
    'an unknown fee component is omitted, never printed as a dash')
  assert.equal(S.econVerdict({ status: 'unavailable', usage_usd: null, difference_usd: null,
    fees_window_by_currency: [] }, ['—'], en), null)
  assert.equal(S.econVerdict(null, [], en), null)
  assert.equal(S.econVerdict({ ...headline(), usage_usd: 0, difference_usd: 0,
    fees_window_by_currency: [{ currency: 'USD', amount: 0 }] }, ['USD 0.00'], en), null,
    'no spend and no usage carry no worth-it story')
  assert.equal(S.econVerdict({ ...headline(), usage_usd: null, difference_usd: 5 }, lines, en), null,
    'a difference without attributed usage is inconsistent and stays unnarrated')
  const mixed = S.econVerdict({ ...headline(), difference_usd: null, status: 'unavailable' },
    ['USD 20.00', 'GBP 4.25'], en)
  assert.match(mixed.text, /USD 20\.00 · GBP 4\.25/,
    'mixed currencies stay separate, never summed')
  const zhAhead = S.econVerdict({ ...headline(), difference_usd: 3, usage_usd: 23 }, lines, zh)
  assert.equal(zhAhead.tone, 'ahead')
  assert.match(zhAhead.text, /不是实际节省的现金/)
  const zhBoth = S.econVerdict({ ...headline(), status: 'unavailable', difference_usd: null }, lines, zh)
  assert.match(zhBoth.text, /完整比较不可用/)
})

test('econVerdict withholds a definitive verdict for theoretical and indicative headlines', () => {
  const headline = (over = {}) => ({ status: 'ok', usage_usd: 5, difference_usd: -15,
    fees_window_by_currency: [{ currency: 'USD', amount: 20 }],
    verdict: 'theoretical', theoretical: true, fx_aged: false, ...over })
  const lines = ['USD 20.00']
  // F116: a negative theoretical comparison is never narrated as a loss.
  const theoretical = S.econVerdict(headline(), lines, en)
  assert.equal(theoretical.tone, 'partial')
  assert.match(theoretical.text, /Theoretical comparison on observed usage/)
  assert.match(theoretical.text, /USD 20\.00/)
  assert.match(theoretical.text, /\$5\.00/)
  assert.doesNotMatch(theoretical.text, /exceed|favours|matches fees/)
  // F117: an aged FX rate alone reads as indicative, not theoretical.
  const indicative = S.econVerdict(headline({ theoretical: false, fx_aged: true }), lines, en)
  assert.equal(indicative.tone, 'partial')
  assert.match(indicative.text, /Indicative comparison/)
  assert.match(indicative.text, /over 30 days old/)
  assert.doesNotMatch(indicative.text, /exceed|favours/)
  // Theoretical wins when both apply; the headline notes carry the FX detail.
  const both = S.econVerdict(headline({ fx_aged: true }), lines, en)
  assert.match(both.text, /Theoretical comparison/)
  // F116 audit: unattributed usage without a quiet subscription names the
  // unattributed gap, never a quiet account; indicative still wins over it.
  const unattributed = S.econVerdict(
    headline({ theoretical: false, fx_aged: false, unattributed_gap: true }), lines, en)
  assert.equal(unattributed.tone, 'partial')
  assert.match(unattributed.text, /unattributed usage is not counted/)
  assert.doesNotMatch(unattributed.text, /quiet subscription|exceed|favours/)
  const fxOverUnattributed = S.econVerdict(
    headline({ theoretical: false, fx_aged: true, unattributed_gap: true }), lines, en)
  assert.match(fxOverUnattributed.text, /Indicative comparison/)
  // An explicit definitive verdict and a missing flag both narrate normally.
  const definitive = S.econVerdict(headline({ verdict: 'definitive', theoretical: false }), lines, en)
  assert.equal(definitive.tone, 'behind')
  const legacy = S.econVerdict({ status: 'ok', usage_usd: 5, difference_usd: -15,
    fees_window_by_currency: [{ currency: 'USD', amount: 20 }] }, lines, en)
  assert.equal(legacy.tone, 'behind',
    'an older backend without verdict flags keeps the previous behaviour')
  const zhTheoretical = S.econVerdict(headline(), lines, zh)
  assert.match(zhTheoretical.text, /理论比较/)
  assert.doesNotMatch(zhTheoretical.text, /有利|超出/)
  const zhIndicative = S.econVerdict(headline({ theoretical: false, fx_aged: true }), lines, zh)
  assert.match(zhIndicative.text, /参考性比较/)
  const zhUnattributed = S.econVerdict(
    headline({ theoretical: false, fx_aged: false, unattributed_gap: true }), lines, zh)
  assert.match(zhUnattributed.text, /未归属用量未计入/)
})

test('a failed provider call is explained neutrally and kept out of attention', () => {
  // F110: the sentence names the failure, the counted usage and the
  // unpriceable value — and the code never routes to attention or an action.
  const sentence = S.econBlockerText({ code: 'call_failed' }, en)
  assert.match(sentence, /provider call failed/)
  assert.match(sentence, /still counted/)
  assert.match(sentence, /cannot be priced/)
  assert.doesNotMatch(sentence, /unresolved comparison blocker/)
  assert.equal(S.econBlockerText({ code: 'call_failed' }, zh),
    zh('econBlockCallFailed'))
  assert.equal(S.econBlockerDestination({ code: 'call_failed' }), null,
    'nothing about a past provider error links anywhere')
  assert.ok(S.COSTS_NON_ATTENTION_CODES.has('call_failed'))
})

test('catalogue-only blockers link to catalogue info, never to custom rates', () => {
  // Custom overrides cannot feed the catalogue-driven comparison, so the
  // per-account rows must not route there: catalogue gaps link to the
  // pricing section, where a refresh can genuinely resolve a stale
  // snapshot or the staleness display explains the wait.
  const catalogue = ['provider_price_catalogue_missing', 'provider_not_in_catalogue',
    'price_evidence_missing', 'model_not_in_catalogue', 'missing_base_rate',
    'tier_rate_unavailable', 'cache_rate_unavailable', 'missing_cache_rate',
    'missing_cache_read_rate', 'missing_cache_write_rate']
  for (const code of catalogue) {
    assert.equal(S.econBlockerDestination({ code }), 'pricing', code)
  }
  assert.equal(en('econActionCatalogue'), 'View pricing catalogue info')
  assert.equal(zh('econActionCatalogue'), '查看价格目录信息')
})

test('the Costs stylesheet gives every disclosure a state-changing chevron', () => {
  for (const selector of ['.wm-econ-disclosure>summary::before',
    '.wm-econ-disclosure[open]>summary::before',
    '.wm-cost-attn-accounts summary::before',
    '.wm-cost-attn-accounts[open]>summary::before',
    '.wm-cost-extra summary::before',
    '.wm-cost-extra[open]>summary::before']) {
    assert.ok(S.ECONOMICS_CSS.includes(selector), `Costs styles ${selector}`)
  }
  assert.ok(S.ECONOMICS_CSS.includes('summary:focus-visible'),
    'disclosure headings show keyboard focus')
  assert.ok(S.ECONOMICS_CSS.includes('prefers-reduced-motion'),
    'the chevron respects reduced motion')
})

test('costsPricingSourceLabel translates known sources and keeps unknown ones', () => {
  assert.equal(S.costsPricingSourceLabel('models.dev cache (models_dev_cache.json)', en),
    'models.dev pricing catalogue (local cache)')
  assert.equal(S.costsPricingSourceLabel('models.dev cache (models_dev_cache.json) + official check 2026-11-01', en),
    'models.dev pricing catalogue (local cache) + official check 2026-11-01')
  assert.equal(S.costsPricingSourceLabel('bundled models.dev snapshot', en), 'bundled pricing snapshot')
  assert.equal(S.costsPricingSourceLabel('none', en), 'source unavailable')
  assert.equal(S.costsPricingSourceLabel('FutureSource 2.0', en), 'FutureSource 2.0')
  assert.equal(S.costsPricingSourceLabel('models.dev cache (models_dev_cache.json)', zh),
    'models.dev 价格目录（本地缓存）')
  assert.equal(S.costsPricingSourceLabel(null, en), null)
})

test('stageFxDraft pins the revision from staging start, not the latest fetch', () => {
  // F125 review: a draft staged at rev-1 keeps rev-1 across later edits
  // even after the saved document moves to rev-2, so the retry 409s
  // instead of silently replacing the other editor's rates.
  const first = S.stageFxDraft(null, 'id', [{ currency: 'GBP' }], 'rev-1')
  assert.deepEqual(first, { origin: 'id', rates: [{ currency: 'GBP' }], rev: 'rev-1' })
  const second = S.stageFxDraft(first, 'id', [{ currency: 'GBP' }, { currency: 'EUR' }], 'rev-2')
  assert.equal(second.rev, 'rev-1', 'later edits keep the original revision')
  // A new draft after discarding (or on another connection) starts fresh.
  assert.equal(S.stageFxDraft(null, 'id', [], 'rev-2').rev, 'rev-2')
  assert.equal(S.stageFxDraft({ origin: 'other', rates: [], rev: 'rev-1' }, 'id', [], 'rev-2').rev, 'rev-2')
  assert.equal(S.stageFxDraft(null, 'id', [], null).rev, null)
})

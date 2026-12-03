/**
 * Overview financial semantics, structure and copy — rendered browserlessly.
 *
 * These assertions used to run inside `overview-layout.test.mjs`, once per
 * layout case (three widths × two themes × two locales) under `--dump-dom`:
 * the evidence kinds, their scopes, the caveats, the pricing action label and
 * the model ranking were re-verified twelve times per locale behind a Chromium
 * start and a virtual-time budget. None of them is geometry, so they belong
 * here — where they fail on the assertion in about a second.
 *
 * The payload is the SAME one the Chromium harness renders:
 * `test/overview-fixtures.mjs` is the single definition.
 *
 * Setup once: npm ci --prefix test/harness
 * Run with:   bash scripts/node-tests.sh browserless
 */
import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { flat, loadPageHarness, translatorFor } from './render-harness.mjs'
import { overviewAnalytics, overviewLedgerDays, overviewTransport } from './overview-fixtures.mjs'

const harness = await loadPageHarness()
const { T, React, ReactDOMClient, QueryClientProvider, queryClient, i18nBackend, plugin, dom, flush } = harness

plugin.register({
  rest: overviewTransport({ requiredContract: T.REQUIRED_BACKEND_CONTRACT }),
  storage: { get: (_key, fallback) => fallback, set() {}, delete() {} },
  register() {}, registerMany() {}, onDispose() {}, onEvent: () => () => {},
  setTimeout: fn => { const timer = setTimeout(fn, 0); return () => clearTimeout(timer) },
  setInterval: () => () => {}, addEventListener: () => () => {},
  os: {}, pet: null, i18n: { register() {}, t: key => key },
})

const roots = []

/**
 * Render the real OverviewPage over the shared fixture.
 *
 * The previous page is unmounted first: two mounted Overview pages share the
 * tooltip atom and the query cache, and an assertion left on the earlier
 * screen could pass vacuously.
 */
const boot = async ({ locale = 'en' } = {}) => {
  while (roots.length) {
    const previous = roots.pop()
    try { await React.act(async () => { previous.unmount() }) } catch { /* already gone */ }
  }
  queryClient.clear()
  T.$ledgerTab.set('overview')
  T.$infoOpen.set(null)
  T.$ledger.set({ ...T.emptyLedger(), days: overviewLedgerDays() })
  i18nBackend.t = translatorFor(T.I18N, locale)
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

/** One headline card, by its own kind rather than its position. */
const cardOf = (container, kind) => {
  const card = container.querySelector(`[data-kpi="${kind}"]`)
  assert.ok(card, `the ${kind} card renders`)
  const text = flat(card.textContent)
  return {
    card,
    text,
    label: flat(card.querySelector('.wm-kpi-eyebrow')?.textContent),
    figure: flat(card.querySelector('.wm-kpi-figure')?.textContent),
    scope: flat(card.querySelector('.wm-kpi-scope')?.textContent),
    provenance: flat(card.querySelector('.wm-kpi-prov')?.textContent),
  }
}

const LOCALES = ['en', 'zh']

test('Overview separates the four evidence kinds and their scopes, in both languages', async () => {
  for (const locale of LOCALES) {
    const container = await boot({ locale })
    const cards = [...container.querySelectorAll('.wm-product-summary .wm-kpi')]
    assert.deepEqual(cards.map(card => card.dataset.kpi),
      ['recorded-usage', 'actual-charges', 'api-equivalent-estimate', 'saved-fees'],
      `${locale}: four financial cards, in the accepted evidence order`)

    // Recorded usage: a local ledger price for every profile this calendar
    // month, labelled as a priced-at-capture value and never as a charge.
    const recorded = cardOf(container, 'recorded-usage')
    assert.equal(recorded.figure, T.fmtUsd(0.42),
      `${locale}: the recorded figure is the settled Desktop subtotal (${recorded.figure})`)
    assert.equal(recorded.scope, T.I18N[locale].ovRecordedScope,
      `${locale}: the recorded card states its window and scope`)
    assert.match(recorded.scope, locale === 'en' ? /all profiles.*calendar month to date/i : /所有配置文件.*本日历月至今/,
      `${locale}: recorded usage covers all profiles, calendar month to date`)
    assert.match(recorded.provenance, locale === 'en' ? /Desktop ledger.*not charges/i : /桌面账本.*并非服务商费用/,
      `${locale}: recorded usage is a ledger price, not a charge`)
    assert.match(recorded.provenance, locale === 'en'
      ? /Some activity has incomplete coverage/
      : /部分活动的覆盖不完整/,
      `${locale}: ledger-level gaps are stated in the provenance line, not a pill`)
    assert.equal(recorded.card.querySelector('.wm-certainty'), null,
      `${locale}: the recorded card carries no routine pills`)
    const pricingRow = [...container.querySelectorAll('.wm-overview-attention li')]
      .find(li => li.textContent.includes(T.I18N[locale].ovPricingTitle))
    assert.ok(pricingRow,
      `${locale}: unpriced usage keeps its actionable attention row instead of a Partial pill`)

    // Actual provider charges: absent evidence keeps its own words and never
    // becomes a zero, a coverage count or a fraction of the aggregates.
    const charges = cardOf(container, 'actual-charges')
    assert.equal(charges.figure, T.I18N[locale].ovNotRecorded,
      `${locale}: a missing provider charge is Not recorded, never zero`)
    assert.equal(charges.card.querySelector('.wm-certainty'), null,
      `${locale}: the charge card states Not recorded once, with no repeated evidence pill`)
    assert.doesNotMatch(charges.text, /[$£€]0\.00/,
      `${locale}: absent charge evidence is never printed as a zero amount`)
    assert.doesNotMatch(charges.text, /covers|\b\d+ of \d+ records\b/i,
      `${locale}: aggregate totals do not imply per-call charge coverage`)

    // The API-equivalent estimate is the active profile over a rolling window,
    // so it can never be added to the all-profile recorded figure.
    const estimate = cardOf(container, 'api-equivalent-estimate')
    assert.equal(estimate.figure, T.fmtUsd(12.34),
      `${locale}: the estimate is the 30-day analytics subtotal (${estimate.figure})`)
    assert.match(estimate.scope, locale === 'en' ? /active profile.*rolling 30 days/i : /当前配置文件.*滚动 30 天/,
      `${locale}: the estimate names the active profile and its rolling window`)
    assert.equal(estimate.card.querySelector('.wm-certainty'), null,
      `${locale}: the estimate card carries no routine pills`)

    // Saved fees: one line per currency and period, partial when a fee is
    // unknown, and never converted into a monthly figure.
    const fees = cardOf(container, 'saved-fees')
    assert.match(fees.figure, /GBP 20\.00\/(mo|月)/,
      `${locale}: the fee card keeps the currency and billing period (${fees.figure})`)
    assert.equal(fees.provenance, T.I18N[locale].ovPlansConfirmedPartial(1, 2),
      `${locale}: the fee card counts confirmed plans and states the unknown-fee exclusion`)
    assert.equal(fees.card.querySelector('.wm-certainty'), null,
      `${locale}: the fee card carries no routine pills`)

    // Nothing may present the two usage amounts as additive.
    const scopeNote = flat(container.querySelector('.wm-scope-note')?.textContent)
    assert.match(scopeNote, locale === 'en'
      ? /unpriced activity is excluded from priced subtotals\./
      : /未定价活动不计入已定价小计。/,
      `${locale}: the scope note states the standing unpriced-exclusion policy`)
    assert.match(scopeNote, locale === 'en' ? /do not add them together/i : /请勿相加/,
      `${locale}: the page explains that the two usage amounts do not add`)
    assert.match(scopeNote, locale === 'en'
      ? /different profiles and periods/
      : /覆盖的配置文件和周期不同/,
      `${locale}: the scope note names why they are not comparable`)
  }
})

test('Overview never prefixes a measured figure with a lower-bound qualifier, in both languages', async () => {
  for (const locale of LOCALES) {
    const container = await boot({ locale })
    for (const kind of ['recorded-usage', 'api-equivalent-estimate']) {
      const { figure } = cardOf(container, kind)
      assert.match(figure, /^\$/, `${locale}: ${kind} leads with the amount (${figure})`)
      assert.doesNotMatch(figure, /at least|至少|≥/i,
        `${locale}: ${kind} keeps the figure prominent, with no lower-bound qualifier`)
    }
  }
})

test('Overview routes fixable pricing gaps to custom rates and keeps review for the rest, in both languages', async () => {
  // WP48/F109: the backend counts unpriced usage a custom rate could still
  // price (fixable catalogue gaps with no matching rule). That remainder
  // earns the Settings fix; anything else keeps the honest Usage review,
  // and a cleared remainder never nags again.
  const variantTransport = totals => {
    const base = overviewTransport({ requiredContract: T.REQUIRED_BACKEND_CONTRACT })
    const analytics = overviewAnalytics()
    return async path => path === '/analytics?days=30'
      ? { ...analytics, totals: { ...analytics.totals, ...totals } }
      : base(path)
  }
  const raw = T.getRest()
  try {
    for (const locale of LOCALES) {
      T.setRest(variantTransport({ unpriced_tokens: 1500, unpriced_calls: 0,
        custom_fixable_tokens: 1500, custom_fixable_calls: 0 }))
      const fixed = await boot({ locale })
      const fixRow = [...fixed.querySelectorAll('.wm-overview-attention li')]
        .find(li => li.textContent.includes(T.I18N[locale].ovPricingTitle))
      assert.ok(fixRow, `${locale}: the pricing row renders for catalogue gaps`)
      assert.ok(fixRow.textContent.includes(T.I18N[locale].ovUnpricedFixable),
        `${locale}: the row names the custom-rate fix`)
      const fixButton = [...fixRow.querySelectorAll('button')]
        .find(button => button.textContent === T.I18N[locale].econActionPricing)
      assert.ok(fixButton, `${locale}: the fixable row offers pricing settings`)
      await React.act(async () => {
        fixButton.dispatchEvent(new MouseEvent('click', { bubbles: true }))
      })
      assert.equal(T.$ledgerTab.get(), 'settings',
        `${locale}: the fix action lands on Settings`)

      // Unpriced usage with nothing left to fix (failed calls, or routes a
      // custom rate already covers): review wording, Usage destination.
      T.setRest(variantTransport({ unpriced_tokens: 1500, unpriced_calls: 3,
        custom_fixable_tokens: 0, custom_fixable_calls: 0 }))
      const review = await boot({ locale })
      const reviewRow = [...review.querySelectorAll('.wm-overview-attention li')]
        .find(li => li.textContent.includes(T.I18N[locale].ovPricingTitle))
      assert.ok(reviewRow, `${locale}: the pricing row renders for unfixable gaps`)
      assert.ok(reviewRow.textContent.includes(T.I18N[locale].ovUnpriced),
        `${locale}: unfixable gaps keep the review wording`)
      const reviewButton = [...reviewRow.querySelectorAll('button')]
        .find(button => button.textContent === T.I18N[locale].ovPricingAction)
      assert.ok(reviewButton, `${locale}: the unfixable row keeps Usage review`)

      // A named fixable gap states the exact route, model and missing rate.
      T.setRest(variantTransport({ unpriced_tokens: 1500, unpriced_calls: 3,
        custom_fixable_tokens: 1500, custom_fixable_calls: 3,
        custom_fixable_detail: { provider: 'xai-oauth', model: 'grok-4',
          reason: 'model_not_in_catalogue', tokens: 1500, calls: 3 } }))
      const named = await boot({ locale })
      const namedRow = [...named.querySelectorAll('.wm-overview-attention li')]
        .find(li => li.textContent.includes(T.I18N[locale].ovPricingTitle))
      assert.ok(namedRow, `${locale}: the pricing row renders for a named gap`)
      assert.ok(namedRow.textContent.includes('grok-4'),
        `${locale}: the row names the model`)
      assert.ok(namedRow.textContent.includes('xai-oauth'),
        `${locale}: the row names the provider route`)
      assert.ok(namedRow.textContent.includes(T.I18N[locale].ovGapModelPrice),
        `${locale}: the row names the missing rate`)
      const namedButton = [...namedRow.querySelectorAll('button')]
        .find(button => button.textContent === T.I18N[locale].econActionPricing)
      assert.ok(namedButton, `${locale}: the named row keeps pricing settings`)
    }
  } finally {
    T.restoreRest(raw)
  }
})

test('Overview keeps a bounded backend subtotal bare, with no pill and no invented attention row, in both languages', async () => {
  // Fully priced rows, but the backend bounds the subtotal (unreported
  // cache counters, retention-unknown rates). Rule 62: the Overview figure
  // stays clean and unprefixed — Usage and the taskbar keep their own
  // ≥/range/+ qualifiers — and no unpriced-calls attention row is invented.
  const raw = T.getRest()
  T.setRest(overviewTransport({ requiredContract: T.REQUIRED_BACKEND_CONTRACT,
    analyticsTotals: {
      unpriced_tokens: 0, unpriced_calls: 0,
      economics: { api_equivalent_basis: 'lower_bound' },
    } }))
  try {
    for (const locale of LOCALES) {
      const container = await boot({ locale })
      const { card, figure } = cardOf(container, 'api-equivalent-estimate')
      assert.match(figure, /^\$/,
        `${locale}: the bounded estimate still leads with the amount (${figure})`)
      assert.doesNotMatch(figure, /at least|至少|≥/i,
        `${locale}: the bounded estimate keeps the figure prominent (${figure})`)
      assert.equal(card.querySelector('.wm-certainty'), null,
        `${locale}: a bounded basis adds no Partial pill to the estimate card`)
      const attention = flat(container.querySelector('.wm-overview-attention')?.textContent)
      assert.doesNotMatch(attention, new RegExp(T.I18N[locale].ovPricingAction.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')),
        `${locale}: a bounded basis adds no pricing-coverage attention row`)
    }
  } finally {
    T.restoreRest(raw)
  }
})

test('Overview keeps five named methodology sections behind one collapsed disclosure, in both languages', async () => {
  for (const locale of LOCALES) {
    const container = await boot({ locale })
    const method = container.querySelector('details.wm-method')
    assert.ok(method, `${locale}: the methodology disclosure uses native details/summary`)
    assert.equal(method.open, false, `${locale}: methodology is collapsed by default`)
    assert.equal(flat(method.querySelector('summary')?.textContent), T.I18N[locale].ovMethodTitle,
      `${locale}: the disclosure names what it holds`)
    assert.equal(method.querySelectorAll('.wm-method-grid h3').length, 5,
      `${locale}: five methodology sections`)
    assert.deepEqual([...method.querySelectorAll('.wm-method-grid h3')].map(el => flat(el.textContent)), [
      T.I18N[locale].ovMethodUsageTitle, T.I18N[locale].ovMethodPricingTitle,
      T.I18N[locale].ovMethodChargesTitle, T.I18N[locale].ovMethodFeesTitle,
      T.I18N[locale].ovMethodModelsTitle,
    ], `${locale}: every methodology section is named`)
    // The two usage bases are explained as different things, not one total.
    assert.match(flat(method.textContent), locale === 'en'
      ? /not payments, invoices or actual provider charges/i
      : /并非付款、发票或实际服务商费用/,
      `${locale}: the methodology says the usage figures are estimates, not charges`)
  }
})

test('Overview ranks recorded calls, names models plainly and keeps their exact IDs, in both languages', async () => {
  for (const locale of LOCALES) {
    const container = await boot({ locale })
    const models = container.querySelector('.wm-overview-models')
    assert.ok(models, `${locale}: the ranking panel renders`)
    assert.equal(flat(models.querySelector('h2')?.textContent), T.I18N[locale].ovModelsTitle,
      `${locale}: the ranking panel names its window`)
    const rows = [...models.querySelectorAll('.wm-overview-model-row')]
    assert.equal(rows.length, 2, `${locale}: both backend models are ranked`)
    assert.equal(flat(rows[0].querySelector('.wm-overview-model-name strong')?.textContent),
      'GPT 5.1 Codex Super Long Model Name For Wrapping',
      `${locale}: a long route renders as its friendly model name`)
    assert.equal(flat(rows[1].querySelector('.wm-overview-model-name strong')?.textContent),
      'Claude Opus 4.6', `${locale}: the second model keeps its friendly name`)
    // The exact route stays reachable, one control per row.
    const ids = [...models.querySelectorAll('.wm-overview-model-name .wm-info-btn')]
    assert.equal(ids.length, 2, `${locale}: every ranked model offers its exact ID`)
    assert.equal(ids[0].getAttribute('aria-label'), T.I18N[locale].ovModelIdInfoLabel,
      `${locale}: the ID control is labelled for assistive technology`)
    await React.act(async () => ids[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })))
    assert.match(flat(container.querySelector('#wm-info-overview-model-0')?.textContent),
      /openai\/gpt-5\.1-codex-super-long-model-name-for-wrapping.*openai-codex/,
      `${locale}: the tooltip carries the exact model and provider IDs`)
    await React.act(async () => T.$infoOpen.set(null))
    // Ranking is calls, and it never re-offers the Usage destination that the
    // page's own attention strip and blank state already provide.
    assert.match(flat(models.textContent), locale === 'en' ? /15 calls/ : /15 次调用/,
      `${locale}: the ranking shows the call count`)
    assert.doesNotMatch(flat(models.textContent), /\$\d/,
      `${locale}: the ranking does not turn call counts into spend`)
    assert.deepEqual([...models.querySelectorAll('button')]
      .map(button => flat(button.textContent))
      .filter(label => label === T.I18N[locale].ovOpenUsage), [],
      `${locale}: Most-used models does not repeat the Usage shortcut`)
  }
})

test('Overview carries a concise Subscription value headline that links to Costs, in both languages', async () => {
  // F19: one flowing line — label, compact figures, status, inline link.
  // The fixture headline is unreadable, so the fail-closed None line renders.
  for (const locale of LOCALES) {
    const container = await boot({ locale })
    const strip = container.querySelector('[data-overview-econ]')
    assert.ok(strip, `${locale}: the Subscription value strip renders`)
    assert.equal(strip.tagName, 'P', `${locale}: the strip is one flowing paragraph`)
    assert.equal(flat(strip.querySelector('strong')?.textContent),
      T.I18N[locale].econOverviewLabel, `${locale}: the strip is labelled plainly`)
    assert.match(flat(strip.textContent),
      new RegExp(T.I18N[locale].econOverviewNone.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')),
      `${locale}: an unreadable headline says so instead of implying a comparison`)
    const links = [...strip.querySelectorAll('button')]
      .filter(button => flat(button.textContent) === T.I18N[locale].econOverviewSeeCosts)
    assert.equal(links.length, 1, `${locale}: exactly one See Costs link`)
    await React.act(async () => links[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })))
    assert.equal(T.$ledgerTab.get(), 'costs', `${locale}: the link navigates to Costs`)
  }
})

test('the Subscription value strip states figures, currencies and no-verdict labels, in both languages', async () => {
  // F19 main display path: readable headlines render compact figures with
  // a status, mixed currencies stay separate, and theoretical/indicative
  // comparisons name their no-verdict label instead of a worth-it story.
  const strip = async (locale, headline) => {
    const identity = T.membershipIdentityNow()
    i18nBackend.t = translatorFor(T.I18N, locale)
    const container = document.createElement('div')
    document.body.appendChild(container)
    const root = ReactDOMClient.createRoot(container)
    roots.push(root)
    await React.act(async () => {
      root.render(React.createElement(QueryClientProvider, { client: queryClient },
        React.createElement(T.OverviewEconomics, {
          economics: { data: { identity, headline, groups: headline.groups || [] },
            isPending: false },
          identity,
        })))
    })
    await flush()
    return container.querySelector('[data-overview-econ]')
  }
  const headline = (over = {}) => ({
    status: 'ok', verdict: 'definitive', usage_usd: 2.0,
    fees_window_by_currency: [{ currency: 'USD', amount: 19.37 }],
    groups: [{ currency: 'USD', window_fee_complete: true }], ...over,
  })
  for (const locale of LOCALES) {
    const ok = await strip(locale, headline())
    assert.match(flat(ok.textContent), /USD 19\.37/, `${locale}: the window fee renders`)
    assert.match(flat(ok.textContent), /\$2\.00/, `${locale}: the attributed usage renders`)
    assert.match(flat(ok.textContent),
      new RegExp(T.I18N[locale].econStatusOk), `${locale}: a definitive comparison reads Complete`)
    const partial = await strip(locale, headline({ status: 'partial', verdict: 'none' }))
    assert.match(flat(partial.textContent),
      new RegExp(T.I18N[locale].econStatusPartial), `${locale}: a partial comparison reads Partial`)
    const theoretical = await strip(locale,
      headline({ verdict: 'theoretical', theoretical: true, fx_aged: false }))
    assert.match(flat(theoretical.textContent),
      new RegExp(T.I18N[locale].econOverviewTheoretical.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')),
      `${locale}: a theoretical comparison names its no-verdict label`)
    const unattributed = await strip(locale,
      headline({ verdict: 'theoretical', theoretical: false, fx_aged: false, unattributed_gap: true }))
    assert.match(flat(unattributed.textContent),
      new RegExp(T.I18N[locale].econOverviewTheoretical.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')),
      `${locale}: an unattributed gap reads Theoretical, never a verdict`)
    const indicative = await strip(locale,
      headline({ verdict: 'theoretical', theoretical: false, fx_aged: true }))
    assert.match(flat(indicative.textContent),
      new RegExp(T.I18N[locale].econOverviewIndicative.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')),
      `${locale}: an aged-FX comparison names its no-verdict label`)
    const mixed = await strip(locale, headline({
      fees_window_by_currency: [{ currency: 'USD', amount: 19.37 }, { currency: 'EUR', amount: 9.99 }],
      groups: [{ currency: 'USD', window_fee_complete: true }, { currency: 'EUR', window_fee_complete: true }],
    }))
    assert.match(flat(mixed.textContent), /USD 19\.37/, `${locale}: the USD fee renders`)
    assert.match(flat(mixed.textContent), /EUR 9\.99/, `${locale}: the EUR fee renders beside it`)
    assert.doesNotMatch(flat(mixed.textContent), /29\.36/,
      `${locale}: mixed currencies are never summed`)
  }
})

test('the charges methodology links once to the About FAQ, in both languages', async () => {
  for (const locale of LOCALES) {
    const container = await boot({ locale })
    const method = container.querySelector('details.wm-method')
    const links = [...method.querySelectorAll('button')]
      .filter(button => flat(button.textContent) === T.I18N[locale].ovMethodChargesFaqLink)
    assert.equal(links.length, 1, `${locale}: exactly one FAQ link, in the charges section`)
    assert.equal(flat(links[0].closest('section').querySelector('h3')?.textContent),
      T.I18N[locale].ovMethodChargesTitle, `${locale}: the link sits with the charges explanation`)
    await React.act(async () => links[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })))
    assert.equal(T.$ledgerTab.get(), 'about', `${locale}: the link navigates to About & Support`)
  }
})

test('a failed Overview read names its cause, and a transient failure recovers', async () => {
  // UAT: backend timeouts latched the failure banner with retry:false and
  // no cause. The idempotent read retries once; a persistent failure names
  // its underlying message in the banner.
  const base = overviewTransport({ requiredContract: T.REQUIRED_BACKEND_CONTRACT })
  const raw = T.getRest()
  try {
    for (const locale of LOCALES) {
      let attempts = 0
      T.setRest(async path => {
        if (path === '/analytics?days=30' && ++attempts === 1) {
          throw new Error('Timed out connecting to Hermes backend after 30000ms')
        }
        return base(path)
      })
      const recovered = await boot({ locale })
      await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 2500)) })
      await flush()
      assert.equal(attempts, 2, `${locale}: the read retries once after a transient failure`)
      assert.equal(recovered.querySelectorAll('.wm-alert[role="alert"]').length, 0,
        `${locale}: no failure banner after recovery`)
      T.setRest(async path => {
        if (path === '/analytics?days=30') {
          throw new Error('Timed out connecting to Hermes backend after 30000ms')
        }
        return base(path)
      })
      const failed = await boot({ locale })
      await React.act(async () => { await new Promise(resolve => setTimeout(resolve, 2500)) })
      await flush()
      const alert = failed.querySelector('.wm-alert[role="alert"]')
      assert.ok(alert, `${locale}: the failure banner renders while the read keeps failing`)
      assert.match(flat(alert.textContent), /Timed out connecting to Hermes backend/,
        `${locale}: the banner names the underlying failure`)
      assert.equal(flat(alert.querySelector('p')?.textContent), T.I18N[locale].ovBackendReadFailure,
        `${locale}: the banner leads with plain guidance, not the raw message`)
      const tech = alert.querySelector('details.wm-overview-tech')
      assert.ok(tech, `${locale}: the raw message sits behind a technical disclosure`)
      assert.equal(tech.open, false, `${locale}: the disclosure starts collapsed`)
      assert.equal(flat(tech.querySelector('summary')?.textContent), T.I18N[locale].ovTechDetails,
        `${locale}: the disclosure is labelled`)
      assert.match(flat(tech.textContent), /Timed out connecting to Hermes backend/,
        `${locale}: the disclosure keeps the exact diagnostic`)
    }
  } finally {
    T.restoreRest(raw)
  }
})

test('a mid-fetch identity change keeps the tagged result and never shows it elsewhere', async () => {
  // The UAT latch: gateway-activation churn reads as a connection change
  // mid-fetch. The old post-fetch throw discarded the good result and
  // latched the banner; the tagged result must survive and render only
  // under its own identity.
  const base = overviewTransport({ requiredContract: T.REQUIRED_BACKEND_CONTRACT })
  const raw = T.getRest()
  const connection = T.$scopeConnection.get()
  let release = null
  const gate = new Promise(resolve => { release = resolve })
  let calls = 0
  const sameStore = 'a'.repeat(64)
  T.setRest(async path => {
    if (path === '/health') return { ...await base(path), store_id: sameStore }
    if (path !== '/analytics?days=30') return base(path)
    calls += 1
    const n = calls
    await gate
    const analytics = overviewAnalytics()
    // First fetch belongs to identity A, later ones to B: distinct figures
    // prove which result renders where. The number is captured before the
    // gate: both fetches resolve together after release.
    const listUsd = n === 1 ? 11.11 : 22.22
    return { ...analytics, totals: { ...analytics.totals, list_usd: listUsd } }
  })
  // Mount per identity without clearing the cache between mounts: each
  // mount reads the current identity exactly as a re-rendered page would,
  // and the shared cache proves results land under their own identity.
  const mount = async () => {
    while (roots.length) {
      const previous = roots.pop()
      try { await React.act(async () => { previous.unmount() }) } catch { /* already gone */ }
    }
    T.$ledgerTab.set('overview')
    T.$infoOpen.set(null)
    T.$ledger.set({ ...T.emptyLedger(), days: overviewLedgerDays() })
    i18nBackend.t = translatorFor(T.I18N, 'en')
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
  try {
    queryClient.clear()
    const identityA = T.membershipIdentityNow()
    await mount()
    T.$scopeConnection.set('conn-b')
    const container = await mount()
    release()
    await flush()
    const figure = () => cardOf(container, 'api-equivalent-estimate').figure
    assert.equal(figure(), '$22.22', "B renders its own fetch, never A's tagged result")
    assert.equal(container.querySelectorAll('.wm-alert[role="alert"]').length, 0,
      'no banner while the current identity reads cleanly')
    const cachedA = queryClient.getQueryCache().findAll({
      predicate: query => query.queryKey?.[1] === 'overview-analytics'
        && query.queryKey.includes(T.membershipDataIdentity(identityA)),
    })
    assert.equal(cachedA.length, 1, 'one cached read for the first identity')
    assert.equal(cachedA[0].state.data?.identity, identityA,
      'the successful read keeps its captured identity tag')
    assert.equal(cachedA[0].state.error, null, 'no misthrow latched onto it')
    // Churn settles back: the tagged result renders again, still no banner.
    T.$scopeConnection.set(connection)
    const settled = await mount()
    await flush()
    assert.equal(cardOf(settled, 'api-equivalent-estimate').figure, '$11.11',
      "A renders its own tagged result after churn settles")
    assert.equal(settled.querySelectorAll('.wm-alert[role="alert"]').length, 0,
      'no latched banner from the mid-fetch identity change')
    assert.equal(calls, 2, 'no refetch storm: one read per identity')
  } finally {
    T.$scopeConnection.set(connection)
    T.restoreRest(raw)
  }
})

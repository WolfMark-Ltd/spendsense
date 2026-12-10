// Run: node --test --test-force-exit test/*.test.mjs
//
// Local digest helper regressions through the same stub loader the other
// suites use (no React needed). Rendered-section tests live in
// test/digest-render.test.mjs, which must stay a separate file: tests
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
const stubDir = mkdtempSync(join(process.env.TMPDIR || tmpdir(), 'tcm-dg-'))
const stubFile = join(stubDir, 'plugin.mjs')
writeFileSync(stubFile, stubBody)
const S = (await import(pathToFileURL(stubFile).href)).__test

test('digestQuery keys by identity, window and language', () => {
  const query = S.digestQuery('id-a', 7, 'en')
  assert.deepEqual(query.queryKey, ['spend-sense', 'digest-report', 'id-a', 7, 'en'])
  assert.notDeepEqual(S.digestQuery('id-a', 7, 'en').queryKey, S.digestQuery('id-a', 30, 'en').queryKey)
  assert.notDeepEqual(S.digestQuery('id-a', 30, 'en').queryKey, S.digestQuery('id-a', 30, 'zh').queryKey)
  assert.notDeepEqual(S.digestQuery('id-a', 30, 'en').queryKey, S.digestQuery('id-b', 30, 'en').queryKey)
  assert.equal(S.digestQuery('id-a', 30, 'en').retry, false)
  assert.equal(S.digestQuery('id-a', 30, 'en').enabled, false)
})

test('digestQuery separates project selections while normalising their order', () => {
  const all = S.digestQuery('id-a', 7, 'en')
  const selected = S.digestQuery('id-a', 7, 'en', ['b', 'a'])
  assert.notDeepEqual(all.queryKey, selected.queryKey)
  assert.deepEqual(selected.queryKey, S.digestQuery('id-a', 7, 'en', ['a', 'b']).queryKey)
  assert.notDeepEqual(selected.queryKey, S.digestQuery('id-a', 7, 'en', ['a']).queryKey)
})

test('project report and analytics CSV keep terminal controls out of exported names', () => {
  const ESC = '\u001b'
  const model = `gpt-4o${ESC}[1A${ESC}[2K`
  const provider = `relay${ESC}]0;rewritten`
  const path = `/home/victim/src/proj${ESC}[2K${ESC}[1A`
  const t = key => S.I18N.en[key]
  const totals = {
    calls: 1, tokens: 10, list_usd: 1, api_expenditure_usd: 1,
    economics: { api_equivalent_basis: 'exact' },
  }
  const project = {
    ...totals, id: 'a'.repeat(64), kind: 'repository', path,
    expenditure_calls: 1,
  }
  const report = S.projectReport({
    projects: [project],
    project_months: [{ ...totals, id: project.id, month: '2026-10' }],
    by_model: [{ ...totals, model, provider }],
  }, 7, t)
  const csv = S.analyticsExplorerCsv([{ model, provider, calls: 1, tokens: 10, list_usd: 1 }])
  for (const [place, text] of [['project report', report.markdown], ['analytics csv', csv]]) {
    const raw = [...text].filter(ch => {
      const code = ch.codePointAt(0)
      return code !== 10 && (code < 32 || code === 127 || (code >= 0x80 && code <= 0x9f))
    })
    assert.deepEqual(raw, [], `${place} still contains raw controls`)
    // One backslash: the visible \\x1b text. Markdown then doubles that backslash.
    assert.equal(text.includes('\\x1b'), true, `${place} did not show ESC as text`)
    assert.match(text, /relay/)
  }
  assert.equal(report.markdown.includes('\\\\x1b'), true)
  // The project report prints the display name; the CSV keeps the recorded id.
  assert.match(report.markdown, /proj/)
  assert.match(report.markdown, /GPT/)
  assert.match(csv, /gpt-4o/)
})

test('uiLocale follows the rendered catalogue', () => {
  const en = key => S.I18N.en[key]
  const zh = key => S.I18N.zh[key]
  assert.equal(S.uiLocale(en), 'en')
  assert.equal(S.uiLocale(zh), 'zh')
  assert.equal(S.uiLocale(() => { throw new Error('no i18n') }), 'en')
  assert.equal(S.uiLocale(() => 'reportsTitle'), 'en')
})

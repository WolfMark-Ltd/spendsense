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
  .replace(/\r\n/g, '\n')
  .replace(/import \{[^}]*\} from '@hermes\/plugin-sdk'\n/, stub)
  .replace(/import \{[^}]*\} from 'react'\n/, '')
  .replace(/import \{ jsx, jsxs \} from 'react\/jsx-runtime'\n/, '')
globalThis.window = { location: { hash: '' }, addEventListener() {}, removeEventListener() {} }
const stubDir = mkdtempSync(join(process.env.TMPDIR || tmpdir(), 'tcm-dg-'))
const stubFile = join(stubDir, 'plugin.mjs')
writeFileSync(stubFile, stubBody + '\nexport { downloadProjectsCsv }\n')
const { __test: S, downloadProjectsCsv } = await import(pathToFileURL(stubFile).href)

test('digestQuery keys by identity, window and language', () => {
  const query = S.digestQuery('id-a', 7, 'en')
  assert.deepEqual(query.queryKey, ['spendsense', 'digest-report', 'id-a', 7, 'en'])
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

test('project Markdown and both CSV exports show every C0, DEL and C1 control', async ctx => {
  const codes = Array.from({ length: 65 }, (_, i) => i < 32 ? i : i + 95)
  const controls = String.fromCharCode(...codes)
  const t = key => S.I18N.en[key]
  const totals = { calls: 1, tokens: 10, list_usd: 1, economics: { api_equivalent_basis: 'exact' } }
  const data = {
    projects: ['snap', 'live'].map((name, i) => ({
      ...totals, id: String(i).repeat(64), kind: 'repository', path: '/' + name + '/real' + controls + 'evil',
    })),
    by_model: [{ ...totals, model: 'demo' + controls + 'name', provider: 'route' + controls + 'id' }],
  }
  const markdown = S.projectReport(data, 30, t).markdown
  const explorer = S.analyticsExplorerCsv(data.by_model)
  const blobs = []
  ctx.mock.method(URL, 'createObjectURL', blob => { blobs.push(blob); return 'blob:projects' })
  ctx.mock.method(globalThis, 'setTimeout', callback => callback())
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'document')
  try {
    globalThis.document = {
      createElement: () => ({ click() {}, remove() {} }),
      body: { appendChild() {} },
    }
    downloadProjectsCsv(data, t)
  } finally {
    if (previous) Object.defineProperty(globalThis, 'document', previous)
    else delete globalThis.document
    ctx.mock.restoreAll()
  }
  assert.equal(blobs.length, 1)
  const projects = await blobs[0].text()
  for (const text of [markdown, projects]) {
    for (const marker of ['/snap/real', '/live/real', 'evil']) assert.ok(text.includes(marker), marker)
  }
  assert.ok(markdown.toLowerCase().includes('demo'))
  assert.ok(explorer.includes('demo'))
  for (const text of [markdown, explorer]) {
    for (const marker of ['name', 'route', 'id']) assert.ok(text.includes(marker), marker)
  }
  for (const [label, text] of Object.entries({ markdown, projects, explorer })) {
    assert.doesNotMatch(text, /[\x00-\x09\x0b-\x1f\x7f-\x9f]/, label)
    for (const code of codes) {
      const escape = '\\x' + code.toString(16).padStart(2, '0')
      assert.ok(text.includes(escape), label + ' missing ' + escape)
    }
  }
})

test('uiLocale follows the rendered catalogue', () => {
  const en = key => S.I18N.en[key]
  const zh = key => S.I18N.zh[key]
  assert.equal(S.uiLocale(en), 'en')
  assert.equal(S.uiLocale(zh), 'zh')
  assert.equal(S.uiLocale(() => { throw new Error('no i18n') }), 'en')
  assert.equal(S.uiLocale(() => 'reportsTitle'), 'en')
})

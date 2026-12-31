// Nous Portal details-only readings (#248): a reading Hermes rendered as
// lines (no windows) is "reported", never "unreported" and never zero.
// Loads desktop/plugin.js with the host SDK stubbed, like identity.test.mjs.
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
const host = { state: { focusedSessionId: { get: () => null, listen: () => () => {} }, focusedStoredSessionId: { get: () => null, listen: () => () => {} }, focusedUsage: { get: () => null }, model: { get: () => '' }, profile: { get: () => '' }, focusedSessionProfile: { get: () => '' } }, notify() {}, navigate() {}, request: async () => null }
const useEffect = noop
const useRef = initial => ({ current: initial })
const queryClient = { fetchQuery: async q => q.queryFn(), getQueryData: () => null }
const usePluginI18n = () => (key, ...args) => {
  const entry = I18N.en[key]
  return typeof entry === 'function' ? entry(...args) : entry ?? key
}
const useQuery = () => ({})
const useValue = store => store?.get?.()
const jsx = (type, props, key) => ({ type, props: props || {}, key })
const jsxs = jsx
`
const body = src
  .replace(/import \{[^}]*\} from '@hermes\/plugin-sdk'\n/, stub)
  .replace(/import \{[^}]*\} from 'react'\n/, '')
  .replace(/import \{[^}]*\} from 'react\/jsx-runtime'\n/, '')

const work = mkdtempSync(join(tmpdir(), 'wm-nous-'))
const file = join(work, 'plugin.mjs')
writeFileSync(file, body)
const { __test: T } = await import(pathToFileURL(file).href)

const nousAccount = (providerState, details) => ({
  family: 'nous',
  quota: {
    provider_state: providerState,
    provider_details: details,
    windows: [],
    age_seconds: 30,
  },
  native_probe: { state: 'ok', reason: '' },
})

const LINES = ['Nous credits', 'Top-up credits: $4.63', 'Total usable: $4.63']

test('a details-only Nous reading is reported, not unreported', () => {
  const account = nousAccount('live', LINES)
  const read = T.allowanceReadState(account, { native: true })
  assert.equal(read.state, 'reported')
  const status = T.membershipReadingStatus([], undefined, { account, native: true })
  assert.equal(status.state, 'reported')
})

test('a stale details-only Nous reading is stale, not current', () => {
  const account = nousAccount('stale', LINES)
  assert.equal(T.allowanceReadState(account, { native: true }).state, 'stale')
  const status = T.membershipReadingStatus([], undefined, { account, native: true })
  assert.equal(status.state, 'stale')
})

test('no details and no windows stays unreported, never zero', () => {
  const account = nousAccount('live', [])
  assert.equal(T.allowanceReadState(account, { native: true }).state, 'unreported')
})

test('a reading held past fifteen minutes turns stale on the clock', () => {
  const now = Date.now()
  const account = nousAccount('live', LINES)
  account.quota.age_seconds = 60
  const held = { native: true, now, readAt: now - 20 * 60_000 }
  assert.equal(T.allowanceReadState(account, held).state, 'stale',
    'the fetch was live; the held reading is not')
  assert.equal(T.membershipReadingStatus([], undefined,
    { account, native: true, now, readAt: now - 20 * 60_000 }).state, 'stale')
})

test('the page summary answers for the Portal, not against it', () => {
  const account = nousAccount('absent', [])
  const portal = { state: 'live', details: LINES, age_seconds: 10 }
  const health = T.membershipReadingHealth([account], true, undefined, portal, Date.now())
  assert.equal(health.total, 0, 'the Nous membership is not double-counted')
  assert.equal(health.noReading, 0)
  assert.equal(health.portalState, 'reported')
  assert.match(T.readingHealthText(health), /Nous Portal reported/)
  const bare = T.membershipReadingHealth([account], true)
  assert.equal(bare.noReading, 1, 'with no Portal reading the membership still counts')
})

test('the profile Portal balance suppresses its figures once stale', () => {
  const tree = portal => T.NousPortalBalance({ portal, readAt: Date.now() })
  const fresh = tree({ state: 'live', details: LINES, age_seconds: 10 })
  assert.equal(fresh.props['data-state'], 'reported')
  assert.ok(JSON.stringify(fresh).includes('Top-up credits'),
    'a fresh balance shows the provider lines')
  const stale = tree({ state: 'live', details: LINES, age_seconds: 20 * 60 })
  assert.equal(stale.props['data-state'], 'stale')
  assert.ok(!JSON.stringify(stale).includes('Top-up credits'),
    'an expired balance shows no figures')
})

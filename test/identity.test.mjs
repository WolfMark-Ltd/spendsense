// WP70/F15 identity unification: legacy route redirect and the guarded
// one-time copy of Desktop-local storage from the pre-unification plugin
// namespace. Loads desktop/plugin.js with the host SDK stubbed, the same
// way plugin.test.mjs does, plus a Map-backed localStorage.
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { pathToFileURL } from 'node:url'

const src = readFileSync(new URL('../desktop/plugin.js', import.meta.url), 'utf8')
const stub = `
const atom = value => {
  const listeners = new Set()
  return {
    get: () => value,
    set(next) { value = next; listeners.forEach(fn => fn(next)) },
    listen(fn) { listeners.add(fn); return () => listeners.delete(fn) }
  }
}
const gatewayActivationEpoch = () => 1
const computed = (stores, cb) => {
  const list = Array.isArray(stores) ? stores : [stores]
  return { get: () => cb(...list.map(s => s.get())), listen: () => () => {} }
}
const noop = () => null
const Badge = noop, Button = noop, Codicon = noop, SegmentedControl = noop, Tip = noop
const cn = (...a) => a.filter(Boolean).join(' ')
const host = { state: { focusedSessionId: { get: () => null, listen: () => () => {} }, focusedStoredSessionId: { get: () => null, listen: () => () => {} }, focusedUsage: { get: () => null }, model: { get: () => '' }, profile: { get: () => '' }, focusedSessionProfile: { get: () => '' } }, notify() {}, navigate(p) { globalThis.__nav.push(p); globalThis.window.location.hash = '#' + p }, request: async () => null }
const useEffect = noop
const useRef = initial => ({ current: initial })\nconst queryClient = { fetchQuery: async q => q.queryFn(), getQueryData: () => null }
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

// Map-backed localStorage stand-in for the Electron renderer store.
const makeLocalStorage = () => {
  const map = new Map()
  const store = {
    map,
    failOnSet: null,
    get length() { return map.size },
    key: i => [...map.keys()][i] ?? null,
    getItem: k => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => {
      if (store.failOnSet && k.includes(store.failOnSet)) throw new Error('quota exceeded')
      map.set(k, String(v))
    },
    removeItem: k => { map.delete(k) }
  }
  return store
}

globalThis.__nav = []
globalThis.window = {
  location: { hash: '' },
  addEventListener() {}, removeEventListener() {},
  localStorage: makeLocalStorage()
}
const dir = mkdtempSync(join(process.env.TMPDIR || tmpdir(), 'spendsense-identity-'))
const file = join(dir, 'plugin.mjs')
writeFileSync(file, body)
const mod = await import(pathToFileURL(file).href)
const { __test: T } = mod
const plugin = mod.default

const LEGACY_PREFIX = 'hermes.plugin.spend-sense.'
const CURRENT_PREFIX = 'hermes.plugin.spendsense.'
const raw = () => globalThis.window.localStorage

const resetState = () => {
  raw().map.clear()
  raw().failOnSet = null
  globalThis.__nav.length = 0
  globalThis.window.location.hash = ''
}

test('identity constants are spendsense with confined legacy constants', () => {
  assert.equal(T.ID, 'spendsense')
  assert.equal(T.LEDGER_ROUTE, '/spendsense')
  assert.equal(T.LEGACY_LEDGER_ROUTE, '/spend-sense')
  assert.equal(T.LEGACY_STORAGE_ID, 'spend-sense')
})

test('legacyRouteTarget maps only legacy ledger routes', () => {
  assert.equal(T.legacyRouteTarget('/spend-sense'), '/spendsense')
  assert.equal(T.legacyRouteTarget('/spend-sense?tab=usage'), '/spendsense?tab=usage')
  assert.equal(T.legacyRouteTarget('/spend-sense/extra'), '/spendsense/extra')
  assert.equal(T.legacyRouteTarget('/spend-senses'), null)
  assert.equal(T.legacyRouteTarget('/spendsense'), null)
  assert.equal(T.legacyRouteTarget('/settings'), null)
  assert.equal(T.legacyRouteTarget(null), null)
  assert.equal(T.legacyRouteTarget(undefined), null)
})

test('isAnyLedgerRoute covers both spellings and rejects lookalikes', () => {
  assert.equal(T.isAnyLedgerRoute('/spendsense'), true)
  assert.equal(T.isAnyLedgerRoute('/spend-sense?x=1'), true)
  assert.equal(T.isAnyLedgerRoute('/spend-senses'), false)
  assert.equal(T.isAnyLedgerRoute('/'), false)
})

test('onHashChange redirects a legacy hash to /spendsense', () => {
  resetState()
  globalThis.window.location.hash = '#/spend-sense'
  T.onHashChange({ oldURL: 'app://x/#/settings' })
  assert.equal(globalThis.__nav.at(-1), '/spendsense')
  assert.equal(globalThis.window.location.hash, '#/spendsense')
})

test('migrateLegacyStorage copies every legacy key when current is empty', () => {
  resetState()
  raw().setItem(LEGACY_PREFIX + 'ledger.v2', '{"v":2}')
  raw().setItem(LEGACY_PREFIX + 'range', '"month"')
  raw().setItem('hermes.plugin.other.keep', '1')
  const result = T.migrateLegacyStorage()
  assert.equal(result.copied, 2)
  assert.equal(raw().getItem(CURRENT_PREFIX + 'ledger.v2'), '{"v":2}')
  assert.equal(raw().getItem(CURRENT_PREFIX + 'range'), '"month"')
  // Legacy keys retained for rollback; unrelated namespaces untouched.
  assert.equal(raw().getItem(LEGACY_PREFIX + 'ledger.v2'), '{"v":2}')
  assert.equal(raw().getItem('hermes.plugin.other.keep'), '1')
})

test('migrateLegacyStorage refuses to overwrite a non-empty current namespace', () => {
  resetState()
  raw().setItem(LEGACY_PREFIX + 'ledger.v2', '{"v":2,"origin":"legacy"}')
  raw().setItem(CURRENT_PREFIX + 'ledger.v2', '{"v":2,"origin":"current"}')
  const result = T.migrateLegacyStorage()
  assert.equal(result.copied, 0)
  assert.equal(result.skipped, 'current-nonempty')
  assert.equal(raw().getItem(CURRENT_PREFIX + 'ledger.v2'), '{"v":2,"origin":"current"}')
  assert.equal(raw().getItem(CURRENT_PREFIX + 'range'), null)
})

test('migrateLegacyStorage is a no-op without legacy data', () => {
  resetState()
  const result = T.migrateLegacyStorage()
  assert.equal(result.copied, 0)
  assert.equal(result.skipped, 'no-legacy-data')
})

test('a failed storage copy rolls back its partial writes', () => {
  resetState()
  raw().setItem(LEGACY_PREFIX + 'ledger.v2', '{"v":2}')
  raw().setItem(LEGACY_PREFIX + 'range', '"month"')
  raw().failOnSet = 'range'
  const result = T.migrateLegacyStorage()
  assert.equal(result.copied, 0)
  assert.equal(result.skipped, 'failed')
  assert.equal(raw().getItem(CURRENT_PREFIX + 'ledger.v2'), null)
  assert.equal(raw().getItem(CURRENT_PREFIX + 'range'), null)
  assert.equal(raw().getItem(LEGACY_PREFIX + 'ledger.v2'), '{"v":2}')
})

test('an interrupted copy is recovered from its marker on the next launch', () => {
  resetState()
  // Simulate process death mid-copy: marker + first planned key landed,
  // the ledger did not. Restart must drop the partial target and complete.
  raw().setItem(LEGACY_PREFIX + 'ledger.v2', '{"v":2}')
  raw().setItem(LEGACY_PREFIX + 'range', '"month"')
  raw().setItem(CURRENT_PREFIX + 'range', '"month"')
  raw().setItem(CURRENT_PREFIX + 'migration-incomplete', JSON.stringify(['ledger.v2', 'range']))
  const result = T.migrateLegacyStorage()
  assert.equal(result.copied, 2)
  assert.equal(raw().getItem(CURRENT_PREFIX + 'ledger.v2'), '{"v":2}')
  assert.equal(raw().getItem(CURRENT_PREFIX + 'range'), '"month"')
  assert.equal(raw().getItem(CURRENT_PREFIX + 'migration-incomplete'), null)
})

test('marker recovery never touches keys outside the migration plan', () => {
  resetState()
  raw().setItem(LEGACY_PREFIX + 'ledger.v2', '{"v":2,"origin":"legacy"}')
  raw().setItem(CURRENT_PREFIX + 'ledger.v2', '{"v":2,"origin":"partial"}')
  raw().setItem(CURRENT_PREFIX + 'independent', '"keep-me"')
  raw().setItem(CURRENT_PREFIX + 'migration-incomplete', JSON.stringify(['ledger.v2']))
  const result = T.migrateLegacyStorage()
  // Planned partial target removed; independent key keeps the copy skipped.
  assert.equal(result.copied, 0)
  assert.equal(result.skipped, 'current-nonempty')
  assert.equal(raw().getItem(CURRENT_PREFIX + 'ledger.v2'), null)
  assert.equal(raw().getItem(CURRENT_PREFIX + 'independent'), '"keep-me"')
  assert.equal(raw().getItem(CURRENT_PREFIX + 'migration-incomplete'), null)
  assert.equal(raw().getItem(LEGACY_PREFIX + 'ledger.v2'), '{"v":2,"origin":"legacy"}')
})

test('clearLegacyStorageCopies honours the caller scope', () => {
  resetState()
  raw().setItem(LEGACY_PREFIX + 'ledger.v2', '{"v":2}')
  raw().setItem(LEGACY_PREFIX + 'range', '"month"')
  raw().setItem(CURRENT_PREFIX + 'ledger.v2', '{"v":2}')
  raw().setItem('hermes.plugin.other.keep', '1')
  // Preference-reset scope: matching preference copies only, ledger kept.
  T.clearLegacyStorageCopies(['range', 'view', 'group', 'basis', 'automatic-model-options'])
  assert.equal(raw().getItem(LEGACY_PREFIX + 'range'), null)
  assert.equal(raw().getItem(LEGACY_PREFIX + 'ledger.v2'), '{"v":2}')
  // Unscoped clear removes the rest of the legacy namespace only.
  T.clearLegacyStorageCopies()
  assert.equal(raw().getItem(LEGACY_PREFIX + 'ledger.v2'), null)
  assert.equal(raw().getItem(CURRENT_PREFIX + 'ledger.v2'), '{"v":2}')
  assert.equal(raw().getItem('hermes.plugin.other.keep'), '1')
})

test('registration restores only a recognised stored tab and disposes its listener', () => {
  resetState()
  const values = new Map()
  const disposers = []
  const ctx = {
    storage: {
      get: (key, fallback) => values.get(key) ?? fallback,
      set: (key, value) => values.set(key, value),
      remove: key => values.delete(key)
    },
    os: null, rest: async () => ({}), i18n: { register() {}, t: k => k },
    register() {}, onEvent() {}, setInterval: () => () => {},
    onDispose: fn => disposers.push(fn)
  }
  const dispose = () => disposers.splice(0).forEach(fn => fn())
  window.location.hash = '#settings'
  plugin.register(ctx)
  assert.equal(T.$ledgerTab.get(), 'overview')
  T.goLedgerTab('reports')
  assert.equal(values.get('ledger-tab'), 'reports')
  dispose()
  T.goLedgerTab('costs')
  plugin.register(ctx)
  assert.equal(T.$ledgerTab.get(), 'reports')
  dispose()
  values.set('ledger-tab', 'invalid')
  plugin.register(ctx)
  assert.equal(T.$ledgerTab.get(), 'overview')
  dispose()
})

test('register copies legacy storage before reading the ledger', t => {
  resetState()
  const ledger = { v: 2, days: {}, legacyRates: {}, rates: {}, sessions: {}, since: null, snapshots: {} }
  raw().setItem(LEGACY_PREFIX + 'ledger.v2', JSON.stringify(ledger))
  raw().setItem(LEGACY_PREFIX + 'range', '"month"')
  // Host ctx.storage semantics: JSON values under hermes.plugin.<id>.*
  const store = {
    get: (k, fallback) => {
      const value = raw().getItem(CURRENT_PREFIX + k)
      return value === null ? fallback : JSON.parse(value)
    },
    set: (k, v) => raw().setItem(CURRENT_PREFIX + k, JSON.stringify(v)),
    remove: k => raw().removeItem(CURRENT_PREFIX + k)
  }
  const ctx = {
    storage: store,
    os: null,
    rest: async () => ({}),
    i18n: { register() {}, t: k => k },
    register: () => {},
    onEvent() {},
    setInterval: () => () => {},
    onDispose(fn) { t.after(fn) }
  }
  globalThis.window.location.hash = '#/spend-sense'
  plugin.register(ctx)
  assert.equal(raw().getItem(CURRENT_PREFIX + 'range'), '"month"')
  assert.deepEqual(store.get('ledger.v2', null), ledger)
  // Initial legacy hash redirected on load.
  assert.equal(globalThis.__nav.at(-1), '/spendsense')
})

// Runs last: a failed registration leaves module-level paused state set.
test('register pauses writes when the legacy copy fails, keeping it retryable', () => {
  resetState()
  raw().setItem(LEGACY_PREFIX + 'ledger.v2', '{"v":2}')
  raw().setItem(LEGACY_PREFIX + 'range', '"month"')
  raw().failOnSet = CURRENT_PREFIX
  const store = {
    get: (k, fallback) => {
      const value = raw().getItem(CURRENT_PREFIX + k)
      return value === null ? fallback : JSON.parse(value)
    },
    set: (k, v) => raw().setItem(CURRENT_PREFIX + k, JSON.stringify(v)),
    remove: k => raw().removeItem(CURRENT_PREFIX + k)
  }
  const ctx = {
    storage: store,
    os: null,
    rest: async () => ({}),
    i18n: { register() {}, t: k => k },
    register: () => {},
    onEvent() {},
    setInterval: () => () => {},
    onDispose() {}
  }
  globalThis.window.location.hash = ''
  plugin.register(ctx)
  // Nothing landed in the current namespace, so the copy can retry; the
  // ledger write path is paused rather than silently starting fresh.
  assert.equal(raw().getItem(CURRENT_PREFIX + 'ledger.v2'), null)
  assert.equal(raw().getItem(CURRENT_PREFIX + 'range'), null)
  assert.equal(T.saveLedger(T.emptyLedger()), false)
  assert.equal(raw().getItem(LEGACY_PREFIX + 'ledger.v2'), '{"v":2}')
  raw().failOnSet = null
  const retry = T.migrateLegacyStorage()
  assert.equal(retry.copied, 2)
  assert.equal(raw().getItem(CURRENT_PREFIX + 'ledger.v2'), '{"v":2}')
})

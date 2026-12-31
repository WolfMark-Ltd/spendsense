import { spawn } from 'node:child_process'
import { existsSync, readdirSync } from 'node:fs'
import { fileURLToPath, pathToFileURL } from 'node:url'

// Explicit selection and per-file completion budgets. The third value opts
// into force-exit only for React/jsdom harnesses with lingering handles.
const suites = {
  browserless: [
    ['about', 21, true],
    ['analytics', 59], ['budgets', 33, true], ['cache-savings', 37],
    ['compatibility', 17], ['dashboard-entry', 1], ['digest', 5], ['identity', 13],
    ['digest-render', 27, true], ['economics', 32], ['economics-render', 65, true],
    ['membership', 40], ['membership-scope', 102, true], ['memberships-nous', 6], ['memberships-reading', 10, true],
    ['news', 24],
    ['news-editorial', 51], ['news-groups', 52], ['news-layout.chromium', 16],
    ['news-layout.harness', 4],
    ['news-render', 61, true], ['node-runner', 5], ['plugin', 71], ['query-retention', 21, true], ['recount', 15],
    ['overview-render', 11, true], ['overview-charges', 2, true], ['projects-render', 28, true],
    ['overview-scheduling', 6, true],
    ['reports-layout.chromium', { posix: 19, win32: 17 }], ['reports-layout.devtools', 11],
    ['sidebar', 56, true], ['ui-labels', 58], ['connection-status', 11, true],
    ['usage-render', 14, true],
    ['ux-primitives', 35, true], ['weather', 11], ['weather-render', 9, true],
    ['wp14-fixes', 9],
  ],
  browser: [
    ['about-layout', 1],
    ['budgets-layout', 1], ['costs-layout', 1], ['memberships-cards', 1],
    ['memberships-clarity', 1], ['memberships-disclosure', 1],
    ['memberships-layout', 1], ['memberships-polish', 1], ['memberships-visibility', 1],
    ['news-layout', 7], ['projects-layout', 1], ['overview-layout', 1], ['reports-layout', 1],
    ['settings-layout', 1], ['sidebar-layout', 1], ['tooltip-layout', 1], ['usage-layout', 1],
  ],
}

const root = fileURLToPath(new URL('../', import.meta.url))
const fileName = name => `${name}.test.mjs`

export function checkResult({ error, status, signal, stdout }, expected) {
  if (error || status !== 0 || signal) {
    throw new Error(error?.message || (signal ? `signal ${signal}` : `exit ${status}`))
  }
  const summary = key => [...stdout.matchAll(new RegExp(`^# ${key} (\\d+)\\r?$`, 'gm'))]
  const countIs = (key, n) => {
    const matches = summary(key)
    return matches.length === 1 && Number(matches[0][1]) === n
  }
  // Also check the TAP records: a green summary is insufficient if output
  // was truncated, and skipped/todo cases do not satisfy the pass budget.
  const reported = [...stdout.matchAll(/^ok \d+ - /gm)].length
  if (reported !== expected || !countIs('tests', expected) || !countIs('pass', expected)
      || !['fail', 'cancelled', 'skipped', 'todo'].every(key => countIs(key, 0))) {
    const totals = stdout.match(/^# (?:tests|pass|fail|cancelled|skipped|todo) \d+/gm) || []
    throw new Error(`expected ${expected} passes with a complete summary; got ${reported} TAP records (${totals.join(', ') || 'no summary'})`)
  }
}

async function main([action, mode, selected, ...args]) {
  if (!process.env.SPENDSENSE_TEST_REGISTRY) throw new Error('Use bash scripts/node-tests.sh or scripts/managed-tests.py')
  if (!Object.hasOwn(suites, mode) || args.length || !['--plan', '--run'].includes(action)) {
    throw new Error('invalid managed Node test request')
  }
  // Mirror test/harness/package.json's engines range exactly: a runtime the
  // harness refuses must fail here, with a clear message, rather than later
  // inside jsdom with a syntax or API error.
  const [major, minor, patch] = process.versions.node.split('.').map(Number)
  const atLeast = (wantMajor, wantMinor, wantPatch = 0) => major > wantMajor
    || (major === wantMajor
        && (minor > wantMinor || (minor === wantMinor && patch >= wantPatch)))
  const supported = (atLeast(22, 22, 2) && major < 23)
    || (atLeast(24, 15, 0) && major < 25)
    || major >= 26
  if (!supported) {
    throw new Error('Node.js 22.22.2+ on the 22.x line, 24.15+ on the 24.x line, or 26+, '
      + `is required (found ${process.version})`)
  }
  const isolationFlag = process.allowedNodeEnvironmentFlags.has('--test-isolation')
    ? '--test-isolation=none' : '--experimental-test-isolation=none'
  const declared = Object.values(suites).flat().map(([name]) => fileName(name)).sort()
  // Discovery is a consistency check, not a selection mechanism.
  const actual = readdirSync(new URL('../test/', import.meta.url)).filter(name => name.endsWith('.test.mjs')).sort()
  if (declared.join('\n') !== actual.join('\n')) {
    throw new Error(`Node test inventory mismatch: unlisted ${actual.filter(f => !declared.includes(f))}; missing ${declared.filter(f => !actual.includes(f))}`)
  }
  if (mode === 'browser' && ![
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser',
  ].some(existsSync)) throw new Error('Chrome/Chromium is required for the browser suite')

  const entries = suites[mode].filter(([name]) => !selected || fileName(name) === selected)
  if (!entries.length) throw new Error(`${selected} is not declared in the ${mode} inventory`)
  if (action === '--plan') {
    console.log(JSON.stringify(entries.map(([name]) => fileName(name))))
    return
  }
  if (!selected) throw new Error('managed execution requires one declared file')
  const [[name, count, forceExit]] = entries
  const expected = typeof count === 'number' ? count : count[process.platform === 'win32' ? 'win32' : 'posix']
  const child = spawn(process.execPath, [
    '--test', isolationFlag, ...(forceExit ? ['--test-force-exit'] : []),
    '--test-reporter=tap', `test/${fileName(name)}`,
  ], { cwd: root, stdio: ['ignore', 'pipe', 'inherit'] })
  // Keep TAP complete for the existing checker. The outer supervisor closes
  // the owned group if the publisher or any pipe holder fails to exit.
  const chunks = []
  let size = 0
  const result = await new Promise((resolve, reject) => {
    child.stdout.on('data', chunk => {
      size += chunk.length
      if (size > 16 * 1024 * 1024) {
        child.stdout.destroy()
        reject(new Error('TAP output exceeded 16 MiB'))
      } else {
        chunks.push(chunk)
      }
    })
    child.once('error', reject)
    child.once('close', (status, signal) => resolve({ status, signal }))
  }).catch(error => {
    console.error(`${selected}: ${error.message}`)
    process.exit(1)
  })
  const stdout = Buffer.concat(chunks).toString('utf8')
  try {
    checkResult({ ...result, stdout }, expected)
  } catch (error) {
    console.error(stdout.slice(-12000))
    throw new Error(`${selected}: ${error.message}`)
  }
  console.log(`${selected}: ${expected}/${expected}`)
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  main(process.argv.slice(2)).catch(error => {
    console.error(error.message)
    process.exitCode = 1
  })
}

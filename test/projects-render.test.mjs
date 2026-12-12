import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtempSync, mkdirSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { after, test } from 'node:test'
import { loadPageHarness, translatorFor, ROOT } from './render-harness.mjs'
import { usageTransport } from './usage-fixtures.mjs'

const h = await loadPageHarness({extraExports:"export { $testConnectionId, $testProfile, host } from '@hermes/plugin-sdk'"})
const {T, React, ReactDOMClient, QueryClientProvider, queryClient, i18nBackend, plugin, dom, flush, $testConnectionId, $testProfile, host} = h
const totals = {calls: 2, tokens: 3000, list_usd: .02, api_expenditure_usd: .01, api_expenditure_basis:'exact',
  cache_read_tokens:100, cache_write_tokens:0, cache_read_state:'reported', cache_write_state:'reported',
  economics:{api_equivalent_basis:'exact'}}
const sample = {ok:true, totals, projects:[{...totals,id:'a'.repeat(64),kind:'repository',path:'/synthetic/project'}],
  project_months:[{...totals,id:'a'.repeat(64),month:'2026-12'}], by_model:[], trend:{granularity:'day',buckets:[]}, window:{timezone:'UTC'}}
let projectFailure = false
let projectData = sample
let projectResponder = null
const fallback = usageTransport({requiredContract:T.REQUIRED_BACKEND_CONTRACT})
const os = {}
plugin.register({rest:async path=>{if(String(path).startsWith('/projects?')) { if(projectFailure) throw new Error('offline'); return projectResponder ? projectResponder(String(path)) : projectData } return fallback(path)}, storage:{get:(_k,f)=>f,set(){},delete(){}}, register(){},registerMany(){},onDispose(){},onEvent:()=>()=>{},setTimeout:fn=>{const id=setTimeout(fn,0);return()=>clearTimeout(id)},setInterval:()=>()=>{},addEventListener:()=>()=>{},os,i18n:{register(){},t:k=>k}})
let root
async function boot(locale='en', component=T.ProjectsPage, payload=sample) {
  projectFailure = false; projectResponder = null; projectData = payload; queryClient.clear(); $testConnectionId.set('gateway-a'); $testProfile.set('default')
  i18nBackend.t = translatorFor(T.I18N, locale); T.$projectSelection.set([]); T.$projectDays.set(30)
  const container=document.createElement('div');document.body.appendChild(container);root=ReactDOMClient.createRoot(container)
  await React.act(async()=>root.render(React.createElement(QueryClientProvider,{client:queryClient},React.createElement(component))))
  await flush(5);return container
}
test.afterEach(async()=>{if(root){await React.act(async()=>root.unmount());root=null}queryClient.clear();projectResponder=null})
after(()=>{dom.window.close();h.close()})
test('Projects occupies the requested navigation position',()=>{
  assert.deepEqual(T.LEDGER_TABS.map(row=>row[0]).slice(1,5),['usage','costs','projects','memberships'])
})
test('Projects displays shared totals and a selectable project in both languages',async()=>{
  for(const locale of ['en','zh']) {
    const el=await boot(locale)
    assert.equal(el.querySelectorAll('.wm-usage-summary .wm-kpi').length,4)
    assert.match(el.textContent,/project/)
    assert.ok(el.querySelector('input[type=checkbox]'))
    await React.act(async()=>root.unmount());root=null;el.remove()
  }
})
test('project report preview and Markdown use the same monthly expenditure',()=>{
  const t=translatorFor(T.I18N,'en');const report=T.projectReport(sample,30,t)
  const monthly=report.sections.find(row=>row.id==='months')
  assert.equal(monthly.rows[0][2], '$0.010')
  assert.ok(report.markdown.includes(monthly.rows[0].join(' | ')))
  assert.ok(report.markdown.includes('session workspaces'))
})

test('Reports opens a project report and generates the selected comparison',async()=>{
  const el=await boot('en',T.ReportsRoot)
  const button=[...el.querySelectorAll('button')].find(node=>node.textContent==='Project report')
  assert.ok(button)
  await React.act(async()=>button.click());await flush(5)
  const checkbox=el.querySelector('input[type=checkbox]');assert.ok(checkbox)
  await React.act(async()=>checkbox.click());await flush(4)
  const generate=[...el.querySelectorAll('button')].find(node=>node.textContent==='Generate report')
  assert.ok(generate);await React.act(async()=>generate.click());await flush(6)
  assert.match(el.textContent,/Monthly expenditure/)
  assert.ok([...el.querySelectorAll('button')].find(node=>node.textContent==='Copy Markdown' && !node.disabled))
})

test('a failed refresh cannot export a cached project report as freshly generated',async()=>{
  const el=await boot('en',T.ReportsRoot)
  const open=[...el.querySelectorAll('button')].find(node=>node.textContent==='Project report')
  await React.act(async()=>open.click());await flush(5)
  const generate=[...el.querySelectorAll('button')].find(node=>node.textContent==='Generate report')
  await React.act(async()=>generate.click());await flush(6)
  assert.match(el.textContent,/Monthly expenditure/)
  projectFailure = true
  await React.act(async()=>generate.click());await flush(6)
  assert.match(el.textContent,/Projects could not be loaded/)
  assert.ok([...el.querySelectorAll('button')].find(node=>node.textContent==='Copy Markdown').disabled)
  assert.doesNotMatch(el.textContent,/Monthly expenditure/)
})

test('a generated report is withheld when the interface language changes',async()=>{
  const el=await boot('en',T.ReportsRoot)
  await React.act(async()=>[...el.querySelectorAll('button')].find(node=>node.textContent==='Project report').click());await flush(5)
  await React.act(async()=>[...el.querySelectorAll('button')].find(node=>node.textContent==='Generate report').click());await flush(6)
  assert.match(el.textContent,/Monthly expenditure/)
  i18nBackend.t=translatorFor(T.I18N,'zh')
  await React.act(async()=>root.render(React.createElement(QueryClientProvider,{client:queryClient},React.createElement(T.ReportsRoot))))
  await flush(5)
  assert.doesNotMatch(el.textContent,/Monthly expenditure/)
})
test('Projects exposes a refresh control',async()=>{
  const el=await boot('en')
  const refresh=[...el.querySelectorAll('button')].find(node=>node.textContent.includes('Refresh'))
  assert.ok(refresh)
  await React.act(async()=>refresh.click());await flush(4)
  assert.ok(el.querySelector('input[type=checkbox]'))
})

test('duplicate names stay distinct in the picker and comparison, with details on focus',async()=>{
  const a={...totals,id:'a'.repeat(64),kind:'repository',path:'/synthetic/alpha/project'}
  const b={...totals,id:'b'.repeat(64),kind:'directory',path:'/synthetic/beta/project'}
  const el=await boot('en',T.ProjectsPage,{...sample,projects:[b,a]})
  const labels=[...el.querySelectorAll('.wm-project-option label')]
  assert.deepEqual(labels.map(label=>label.textContent),['project · 2','project · 1'])
  assert.doesNotMatch(el.querySelector('main').textContent,/\/synthetic\//)
  const tips=[...el.querySelectorAll('.wm-project-option .wm-info-btn')]
  assert.equal(tips[0].getAttribute('aria-label'),'Project details: project · 2')
  await React.act(async()=>tips[0].focus());await flush()
  assert.match(el.querySelector('[role=tooltip]').textContent,/Directory: \/synthetic\/beta\/project/)
  assert.equal(el.querySelector('[role=tooltip]').style.whiteSpace,'pre-wrap')
  await React.act(async()=>tips[0].dispatchEvent(new dom.window.KeyboardEvent('keydown',{key:'Escape',bubbles:true})));await flush()
  assert.equal(el.querySelector('[role=tooltip]'),null)
  const checkbox=labels[0].querySelector('input')
  await React.act(async()=>checkbox.click());await flush(3)
  assert.equal(checkbox.checked,true)
  assert.deepEqual(T.$projectSelection.get(),[b.id])
  assert.match(el.querySelector('.wm-project-table').textContent,/project · 1/)
})

test('project report preview shows friendly names while Markdown keeps full paths',async()=>{
  const a={...totals,id:'a'.repeat(64),kind:'repository',path:'/synthetic/alpha/project'}
  const b={...totals,id:'b'.repeat(64),kind:'directory',path:'/synthetic/beta/project'}
  const data={...sample,projects:[a,b],project_months:[{...totals,id:a.id,month:'2026-12'},{...totals,id:b.id,month:'2026-12'}]}
  const t=translatorFor(T.I18N,'en'), report=T.projectReport(data,30,t)
  assert.ok(report.markdown.includes('/synthetic/alpha/project (Repository)'))
  assert.ok(report.markdown.includes('/synthetic/beta/project (Directory)'))
  i18nBackend.t=t
  const el=document.createElement('div');document.body.appendChild(el);root=ReactDOMClient.createRoot(el)
  await React.act(async()=>root.render(React.createElement(QueryClientProvider,{client:queryClient},React.createElement(T.DigestPreview,{report}))))
  assert.doesNotMatch(el.textContent,/\/synthetic\//)
  assert.match(el.querySelector('[data-section=projects]').textContent,/project · 1/)
  assert.match(el.querySelector('[data-section=months]').textContent,/project · 2/)
  const tip=el.querySelector('[data-section=projects] .wm-info-btn')
  await React.act(async()=>tip.focus());await flush()
  assert.match(el.querySelector('[role=tooltip]').textContent,/\/synthetic\/alpha\/project/)
})

test('existing digest project rows render friendly names and retain source paths',async()=>{
  const rows=[['/synthetic/alpha/project (Repository)','1','10','$1'],['/synthetic/beta/project (Directory)','1','20','$2'],['Unattributed','1','30','$3']]
  const report={period:{label:'30d'},sections:[{id:'projects',heading:'Projects',kind:'table',columns:['Project','Calls','Tokens','Value'],rows}],markdown:rows.map(row=>row[0]).join('\n')}
  i18nBackend.t=translatorFor(T.I18N,'en')
  const el=document.createElement('div');document.body.appendChild(el);root=ReactDOMClient.createRoot(el)
  await React.act(async()=>root.render(React.createElement(QueryClientProvider,{client:queryClient},React.createElement(T.DigestPreview,{report}))))
  assert.doesNotMatch(el.textContent,/\/synthetic\//)
  assert.match(el.textContent,/project · 1/);assert.match(el.textContent,/project · 2/);assert.match(el.textContent,/Unattributed/)
  assert.ok(report.markdown.includes('/synthetic/alpha/project (Repository)'))
  assert.equal(el.querySelectorAll('.wm-info-btn').length,2)
})

test('visually identical names caused by whitespace remain distinguishable',async()=>{
  const a={...totals,id:'a'.repeat(64),kind:'repository',path:'/synthetic/project'}
  const b={...totals,id:'b'.repeat(64),kind:'repository',path:'/synthetic/project '}
  const el=await boot('en',T.ProjectsPage,{...sample,projects:[b,a]})
  assert.deepEqual([...el.querySelectorAll('.wm-project-option label')].map(label=>label.textContent),['project · 2','project · 1'])
})

test('project CSV preserves full names and paths',async()=>{
  const el=await boot('en')
  const originalCreate=URL.createObjectURL, originalClick=dom.window.HTMLAnchorElement.prototype.click
  let blob
  try {
    URL.createObjectURL=value=>{blob=value;return 'blob:fixture'}
    dom.window.HTMLAnchorElement.prototype.click=()=>{}
    const download=[...el.querySelectorAll('button')].find(node=>node.textContent==='Download CSV')
    await React.act(async()=>download.click())
    const csv=await blob.text()
    assert.match(csv,/project · \/synthetic\/project \(Repository\)/)
  } finally { URL.createObjectURL=originalCreate;dom.window.HTMLAnchorElement.prototype.click=originalClick }
})

test('report labels match the selector when only some duplicate names are selected',async()=>{
  const all=['alpha','beta','gamma'].map((part,index)=>({...totals,id:String(index).repeat(64),kind:'repository',path:`/synthetic/${part}/project`}))
  const t=translatorFor(T.I18N,'en'),data={...sample,projects:[all[0],all[2]],project_months:[]}
  const report=T.projectReport(data,30,t,all)
  i18nBackend.t=t
  const el=document.createElement('div');document.body.appendChild(el);root=ReactDOMClient.createRoot(el)
  await React.act(async()=>root.render(React.createElement(QueryClientProvider,{client:queryClient},React.createElement(T.DigestPreview,{report}))))
  assert.match(el.textContent,/project · 1/);assert.match(el.textContent,/project · 3/)
  assert.doesNotMatch(el.textContent,/project · 2/)
  assert.ok(report.markdown.includes('/synthetic/gamma/project (Repository)'))
})

test('Chinese digest project details preserve the full path behind the info control',async()=>{
  const rows=[['/synthetic/项目 (代码库)','1','10','$1'],['未归属','1','20','$2']]
  const report={period:{label:'30d'},sections:[{id:'projects',heading:'项目',kind:'table',columns:['项目','调用','令牌','价值'],rows}],markdown:rows.map(row=>row[0]).join('\n')}
  i18nBackend.t=translatorFor(T.I18N,'zh')
  const el=document.createElement('div');document.body.appendChild(el);root=ReactDOMClient.createRoot(el)
  await React.act(async()=>root.render(React.createElement(QueryClientProvider,{client:queryClient},React.createElement(T.DigestPreview,{report}))))
  assert.doesNotMatch(el.textContent,/\/synthetic\//)
  assert.match(el.textContent,/项目/);assert.match(el.textContent,/未归属/)
  await React.act(async()=>el.querySelector('.wm-info-btn').focus());await flush()
  assert.match(el.querySelector('[role=tooltip]').textContent,/代码库：\/synthetic\/项目/)
  assert.ok(report.markdown.includes('/synthetic/项目 (代码库)'))
})

test('duplicate suffixes cannot collide with a real project name',async()=>{
  const a={...totals,id:'a'.repeat(64),kind:'repository',path:'/synthetic/a/foo'}
  const b={...totals,id:'b'.repeat(64),kind:'repository',path:'/synthetic/b/foo'}
  const c={...totals,id:'c'.repeat(64),kind:'repository',path:'/synthetic/c/foo · 1'}
  const el=await boot('en',T.ProjectsPage,{...sample,projects:[a,b,c]})
  const names=[...el.querySelectorAll('.wm-project-option label')].map(label=>label.textContent)
  assert.deepEqual(names,['foo · 2','foo · 3','foo · 1'])
  assert.equal(new Set(names).size,3)
})


test('project report labels include projects added after the picker loaded',()=>{
  const a={...totals,id:'a'.repeat(64),kind:'repository',path:'/synthetic/a/foo'}
  const b={...totals,id:'b'.repeat(64),kind:'repository',path:'/synthetic/b/foo'}
  const c={...totals,id:'c'.repeat(64),kind:'repository',path:'/synthetic/c/foo · 1'}
  const data={...sample,projects:[a,b,c],project_months:[{...totals,id:c.id,month:'2026-12'}]}
  const report=T.projectReport(data,30,translatorFor(T.I18N,'en'),[a,b])
  assert.deepEqual(report.sections[0].row_meta.map(row=>row.label),['foo · 2','foo · 3','foo · 1'])
  assert.equal(report.sections[1].row_meta[0].label,'foo · 1')
})

test('project report clears selection when switching profiles',async()=>{
  const paths=[]
  const el=await boot('en',T.ProjectReportsPage)
  projectResponder=path=>{paths.push(path);return sample}
  await React.act(async()=>el.querySelector('input[type=checkbox]').click());await flush(3)
  await React.act(async()=>$testProfile.set('other'));await flush(5)
  assert.equal(el.querySelector('input[type=checkbox]').checked,false)
  await React.act(async()=>[...el.querySelectorAll('button')].find(n=>n.textContent==='Generate report').click());await flush(5)
  assert.equal(new URL(paths.at(-1),'http://localhost').searchParams.has('selected'),false)
  assert.match(el.textContent,/Monthly expenditure/)
})

test('project report ignores superseded generation successes and failures',async()=>{
  for (const lateFailure of [false,true]) {
    const a={...totals,id:'a'.repeat(64),kind:'repository',path:'/synthetic/a'}
    const b={...totals,id:'b'.repeat(64),kind:'repository',path:'/synthetic/b'}
    const el=await boot('en',T.ProjectReportsPage,{...sample,projects:[a,b]})
    const pending=[]
    projectResponder=path=>new Promise((resolve,reject)=>pending.push({path,resolve,reject}))
    const boxes=el.querySelectorAll('input[type=checkbox]')
    const generate=()=>[...el.querySelectorAll('button')].find(n=>n.textContent==='Generate report').click()
    await React.act(async()=>boxes[0].click());await flush(2)
    await React.act(async()=>generate());await flush(2)
    await React.act(async()=>{boxes[0].click();boxes[1].click()});await flush(2)
    await React.act(async()=>generate());await flush(2)
    assert.equal(pending.length,2)
    await React.act(async()=>pending[1].resolve({...sample,projects:[b]}));await flush(4)
    assert.match(el.textContent,/Monthly expenditure/)
    await React.act(async()=>{
      if (lateFailure) pending[0].reject(new Error('late error'))
      else pending[0].resolve({...sample,projects:[a]})
    });await flush(4)
    assert.match(el.textContent,/Monthly expenditure/)
    assert.doesNotMatch(el.textContent,/Projects could not be loaded/)
    assert.equal([...el.querySelectorAll('button')].find(n=>n.textContent==='Copy Markdown').disabled,false)
    await React.act(async()=>root.unmount());root=null;el.remove()
  }
})

test('late project report copy feedback is ignored after its selection or period changes',async()=>{
  const originalNotify = host.notify
  const notices = []
  host.notify = notice => notices.push(notice)
  let resolveWrite
  os.writeClipboard = () => new Promise(resolve => { resolveWrite = resolve })
  const resolvePendingWrite = async () => {
    assert.equal(typeof resolveWrite, 'function')
    await React.act(async () => { resolveWrite(true) })
    await flush(4)
  }
  try {
    const el = await boot('en',T.ProjectReportsPage)
    const generate = () => [...el.querySelectorAll('button')].find(n=>n.textContent==='Generate report')
    const copy = () => [...el.querySelectorAll('button')].find(n=>n.textContent==='Copy Markdown')
    await React.act(async()=>generate().click());await flush(6)
    assert.match(el.textContent,/Monthly expenditure/)
    await React.act(async()=>copy().click());await flush(2)
    await React.act(async()=>el.querySelector('input[type=checkbox]').click());await flush(2)
    await resolvePendingWrite()
    assert.equal(el.querySelector('.wm-report-feedback'),null)
    assert.deepEqual(notices,[],'a completion for the old selection is not announced')
    await React.act(async()=>generate().click());await flush(6)
    assert.match(el.textContent,/Monthly expenditure/)
    await React.act(async()=>copy().click());await flush(2)
    await React.act(async()=>[...el.querySelectorAll('button')].find(n=>n.textContent==='7d').click());await flush(2)
    await resolvePendingWrite()
    assert.equal(el.querySelector('.wm-report-feedback'),null)
    assert.deepEqual(notices,[],'a completion for the old period is not announced')
    assert.equal(copy().disabled,true,'no report survives the period change')
  } finally {
    host.notify = originalNotify
    delete os.writeClipboard
  }
})

test('project report feedback clears when the period or selection changes',async()=>{
  os.writeClipboard = async () => true
  try {
    const el = await boot('en',T.ProjectReportsPage)
    const generate = () => [...el.querySelectorAll('button')].find(n=>n.textContent==='Generate report')
    const copy = () => [...el.querySelectorAll('button')].find(n=>n.textContent==='Copy Markdown')
    const feedback = () => el.querySelector('.wm-report-feedback')
    await React.act(async()=>generate().click());await flush(6)
    await React.act(async()=>copy().click());await flush(4)
    assert.equal(feedback()?.textContent,'Markdown report copied to the clipboard.')
    await React.act(async()=>[...el.querySelectorAll('button')].find(n=>n.textContent==='7d').click());await flush(4)
    assert.equal(feedback(),null,'a period change clears the copy confirmation')
    await React.act(async()=>generate().click());await flush(6)
    await React.act(async()=>copy().click());await flush(4)
    assert.equal(feedback()?.textContent,'Markdown report copied to the clipboard.')
    await React.act(async()=>el.querySelector('input[type=checkbox]').click());await flush(4)
    assert.equal(feedback(),null,'a selection change clears the copy confirmation')
  } finally {
    delete os.writeClipboard
  }
})

test('a selection that leaves the period stays visible as an absent note, in both languages',async()=>{
  const a={...totals,id:'a'.repeat(64),kind:'repository',path:'/synthetic/a'}
  const b={...totals,id:'b'.repeat(64),kind:'repository',path:'/synthetic/b'}
  const byDays = {30:[a,b],7:[b]}
  for(const locale of ['en','zh']) {
    const el=await boot(locale,T.ProjectsPage,{...sample,projects:[a,b]})
    projectResponder=path=>{
      const url=new URL(path,'http://localhost')
      const days=Number(url.searchParams.get('days'))
      const selected=url.searchParams.get('selected')
      let projects=byDays[days]||[]
      if(selected) { const ids=new Set(selected.split(',')); projects=projects.filter(p=>ids.has(p.id)) }
      return {...sample,projects,project_months:[]}
    }
    await React.act(async()=>el.querySelectorAll('input[type=checkbox]')[0].click());await flush(4)
    assert.deepEqual(T.$projectSelection.get(),[a.id])
    assert.equal(el.querySelector('.wm-project-picker [role=status]'),null,'no note while the selection is listed')
    await React.act(async()=>[...el.querySelectorAll('button')].find(n=>n.textContent==='7d').click());await flush(5)
    const expected=locale==='en'?'1 selected project has no recorded activity in this period.':'1 个所选项目在本周期内没有记录的活动。'
    assert.equal(el.querySelector('.wm-project-picker [role=status]')?.textContent,expected,
      `${locale}: the absent selection is named, not silently filtered`)
    await React.act(async()=>[...el.querySelectorAll('button')].find(n=>n.textContent===(locale==='en'?'All projects':'所有项目')).click());await flush(4)
    assert.deepEqual(T.$projectSelection.get(),[],`${locale}: All projects resets the stale selection`)
    assert.equal(el.querySelector('.wm-project-picker [role=status]'),null,`${locale}: the note clears with the selection`)
    await React.act(async()=>root.unmount());root=null;el.remove()
  }
})

test('an empty period states that no projects were recorded, in both languages',async()=>{
  const empty={calls:0,tokens:0,list_usd:0,api_expenditure_usd:0,api_expenditure_basis:'exact',
    cache_read_tokens:0,cache_write_tokens:0,cache_read_state:'reported',cache_write_state:'reported',
    economics:{api_equivalent_basis:'exact'}}
  for(const locale of ['en','zh']) {
    const el=await boot(locale,T.ProjectsPage,{...sample,totals:empty,projects:[],project_months:[],by_model:[]})
    const expected=locale==='en'?'No projects recorded in this period.':'本周期内没有记录到项目。'
    assert.ok([...el.querySelectorAll('[role=status]')].some(node=>node.textContent===expected),
      `${locale}: the empty period is stated explicitly`)
    assert.equal(el.querySelector('[role=alert]'),null,`${locale}: emptiness is not an error`)
    await React.act(async()=>root.unmount());root=null;el.remove()
  }
})

test('a project report copy that finishes after navigation and a connection change leaves the new page quiet',async()=>{
  const originalNotify = host.notify
  const notices = []
  host.notify = notice => notices.push(notice)
  let resolveWrite
  os.writeClipboard = () => new Promise(resolve => { resolveWrite = resolve })
  try {
    const el = await boot('en',T.ProjectReportsPage)
    const generate = () => [...el.querySelectorAll('button')].find(n=>n.textContent==='Generate report')
    await React.act(async()=>generate().click());await flush(6)
    assert.match(el.textContent,/Monthly expenditure/)
    await React.act(async()=>[...el.querySelectorAll('button')].find(n=>n.textContent==='Copy Markdown').click());await flush(2)
    assert.equal(typeof resolveWrite,'function','the copy is still in flight')
    // Navigate away (unmount), then mount a fresh page and switch it to a
    // new connection before the stale write lands.
    await React.act(async()=>root.unmount());root=null;el.remove()
    const fresh = await boot('en',T.ProjectReportsPage)
    await React.act(async()=>{ $testConnectionId.set('gateway-b') });await flush(4)
    await React.act(async()=>{ resolveWrite(true) });await flush(4)
    assert.equal(fresh.querySelector('.wm-report-feedback'),null,
      'the stale completion cannot announce against the new connection')
    assert.deepEqual(notices,[{kind:'success',message:'Markdown report copied to the clipboard.'}],
      'the unscoped completion toast still fires: the copy genuinely succeeded')
  } finally {
    host.notify = originalNotify
    delete os.writeClipboard
  }
})

test('a failed Projects refresh keeps the retained export with the error visible',async()=>{
  const el=await boot('en')
  const download=[...el.querySelectorAll('button')].find(node=>node.textContent==='Download CSV')
  assert.equal(download.disabled,false)
  projectFailure=true
  await React.act(async()=>[...el.querySelectorAll('button')].find(node=>node.textContent.includes('Refresh')).click());await flush(5)
  assert.match(el.textContent,/Projects could not be loaded/,'the failed refresh is announced')
  assert.equal(download.disabled,false,'the retained same-scope data stays exportable')
  const originalCreate=URL.createObjectURL, originalClick=dom.window.HTMLAnchorElement.prototype.click
  let blob
  try {
    URL.createObjectURL=value=>{blob=value;return 'blob:fixture'}
    dom.window.HTMLAnchorElement.prototype.click=()=>{}
    await React.act(async()=>download.click())
    const csv=await blob.text()
    assert.match(csv,/project · \/synthetic\/project \(Repository\)/,'the export carries the retained rows')
  } finally { URL.createObjectURL=originalCreate;dom.window.HTMLAnchorElement.prototype.click=originalClick }
})

// Keep in parity with the literal-markdown transformation in the Python
// digest. Controls become visible first; email boundaries render as the same text.
function literalMarkdown(value) {
  const text = String(value ?? '').replace(/[\x00-\x1f\x7f-\x9f]/g, c => `\\x${c.charCodeAt(0).toString(16).padStart(2, '0')}`)
  return text.replace(/(@(?=[A-Za-z0-9._-]*\.[A-Za-z0-9]))|(https?):(?=\/\/)|[\\|<>*_`\[\]!~]|(?<=[Ww][Ww][Ww])\./gi,
    (char, mail, scheme) => mail ? '@<!-- -->' : scheme ? `${scheme}\\:` : `\\${char}`)
}

function capturedProjectReport() {
  const python = process.env.SPENDSENSE_TEST_PYTHON || process.env.SPENDSENSE_PYTHON || 'python3'
  const fixtureRoot = mkdtempSync(join(tmpdir(), 'spendsense-project-markdown-'))
  const fixtureHome = join(fixtureRoot, 'hermes-home')
  mkdirSync(fixtureHome)
  const env = {
    PATH: process.env.PATH || '', HOME: fixtureHome, USERPROFILE: fixtureHome,
    HERMES_HOME: fixtureHome,
    HERMES_MODELS_DEV_CACHE: join(fixtureHome, 'models-dev-cache.json'),
    PYTHONPATH: ROOT, PYTHONNOUSERSITE: '1',
    SPENDSENSE_MARKDOWN_FIXTURE_ROOT: fixtureRoot,
    TMPDIR: fixtureRoot, TMP: fixtureRoot, TEMP: fixtureRoot,
    ...(process.env.SYSTEMROOT ? { SYSTEMROOT: process.env.SYSTEMROOT } : {}),
    ...(process.env.WINDIR ? { WINDIR: process.env.WINDIR } : {}),
    ...(process.env.PATHEXT ? { PATHEXT: process.env.PATHEXT } : {}),
  }
  try {
    const result = spawnSync(python, ['test/project_markdown_capture.py'], {
      cwd: ROOT, encoding: 'utf8', env,
      timeout: 15_000, maxBuffer: 1_048_576, killSignal: 'SIGKILL',
    })
    assert.equal(result.error, undefined, result.error?.message || 'fixture process failed')
    assert.equal(result.status, 0, result.stderr || result.stdout)
    return JSON.parse(result.stdout)
  } finally {
    rmSync(fixtureRoot, { recursive: true, force: true })
  }
}

const captured = capturedProjectReport()

function renderGfm(markdown) {
  const python = process.env.SPENDSENSE_TEST_PYTHON || process.env.SPENDSENSE_PYTHON || 'python3'
  const env = {
    PATH: process.env.PATH || '', PYTHONPATH: ROOT, PYTHONNOUSERSITE: '1',
    ...(process.env.SYSTEMROOT ? { SYSTEMROOT: process.env.SYSTEMROOT } : {}),
    ...(process.env.WINDIR ? { WINDIR: process.env.WINDIR } : {}),
    ...(process.env.PATHEXT ? { PATHEXT: process.env.PATHEXT } : {}),
  }
  const result = spawnSync(python, ['test/render_gfm.py'], {
    cwd: ROOT, input: markdown, encoding: 'utf8', env,
    timeout: 15_000, maxBuffer: 1_048_576, killSignal: 'SIGKILL',
  })
  assert.equal(result.error, undefined, result.error?.message || 'GFM renderer failed')
  assert.equal(result.status, 0, result.stderr || result.stdout)
  return result.stdout
}

function escapedProjectCells(captured) {
  assert.deepEqual(
    captured.autolink_samples.map(T.markdownLiteral),
    captured.escaped_autolink_samples,
    'desktop and Python digest escaping must stay in parity for autolinks',
  )
  const escaped = [
    ...captured.project_cells,
    T.modelDisplayName(captured.model),
    captured.provider,
  ].map(literalMarkdown)
  assert.deepEqual(escaped.slice(0, captured.project_cells.length), captured.escaped_project_cells,
    'the desktop literal-text escape must match the usage digest')
  return escaped
}

function assertEscapedMarkdown(markdown, captured) {
  const escaped = escapedProjectCells(captured)
  for (const cell of escaped) assert.ok(markdown.includes(cell), cell)
  for (const raw of captured.raw_active) assert.equal(markdown.includes(raw), false, raw)
}

test('project report Markdown escapes workspace, model, and provider markup', async () => {
  // A slashless image id survives modelDisplayName; the report must still escape it.
  assert.equal(T.modelDisplayName(captured.model), captured.model)
  const t = translatorFor(T.I18N, 'en')
  const report = T.projectReport(captured.report, 30, t)
  const projects = report.sections.find(section => section.id === 'projects')
  assert.equal(projects.kind, 'table')
  assert.equal(projects.rows[0][0], captured.project_cells[0], 'structured preview data keeps the original path')
  const previewHost = document.createElement('div')
  document.body.appendChild(previewHost)
  const preview = ReactDOMClient.createRoot(previewHost)
  i18nBackend.t = t
  try {
    await React.act(async () => preview.render(React.createElement(QueryClientProvider, { client: queryClient },
      React.createElement(T.DigestPreview, { report }))))
    assert.equal(previewHost.querySelector('img'), null)
    assert.equal(previewHost.querySelector('a'), null)
    assert.ok(previewHost.querySelector('[data-section="projects"] table'))
  } finally {
    await React.act(async () => preview.unmount())
    previewHost.remove()
  }
  assertEscapedMarkdown(report.markdown, captured)
})

test('project report stays literal after rendered GFM parsing with Unicode schemes', () => {
  const unicodeScheme = 'http\u017f://model.example/phish'
  const row = { ...captured.report.by_model[0], provider: unicodeScheme }
  const report = T.projectReport(
    { ...captured.report, by_model: [row] }, 30, translatorFor(T.I18N, 'en'))
  const html = renderGfm(report.markdown)

  assert.ok(html.includes(unicodeScheme))
  assert.ok(html.includes('Pay invoice'))
  assert.ok(html.includes('&lt;img'))
  assert.doesNotMatch(html, /<a(?:\s|>)/i)
  assert.doesNotMatch(html, /<img(?:\s|>)/i)
})

test('project report Markdown breaks bare urls and emails in names', () => {
  // The leaf of a workspace path is the first cell text, and provider ids are
  // copied unchanged. modelDisplayName keeps an email address (it only
  // capitalises the first letter), so that address is still an autolink.
  const wwwPath = '/home/victim/src/www.workspace.example'
  const emailPath = '/home/victim/notes/owner@workspace.example'
  const httpsProvider = 'https://provider.example/phish'
  const httpProvider = 'http://provider.example/bill'
  const emailModel = 'owner@model.example'
  const data = {
    ...sample,
    projects: [
      {...totals, id: 'c'.repeat(64), kind: 'repository', path: wwwPath},
      {...totals, id: 'd'.repeat(64), kind: 'directory', path: emailPath},
    ],
    project_months: [],
    by_model: [
      {...totals, model: emailModel, provider: httpsProvider},
      {...totals, model: 'plain', provider: httpProvider},
    ],
  }
  const t = translatorFor(T.I18N, 'en')
  const report = T.projectReport(data, 30, t)
  const projects = report.sections.find(section => section.id === 'projects')
  const modelSection = report.sections.find(section => section.id === 'project-models')
  assert.equal(projects.rows[0][0].includes('www.workspace.example'), true)
  assert.equal(projects.rows[1][0].includes('owner@workspace.example'), true)
  assert.equal(modelSection.rows.some(row => row[1] === httpsProvider), true)
  assert.equal(modelSection.rows.some(row => row[1] === httpProvider), true)
  const shownEmail = T.modelDisplayName(emailModel)
  assert.equal(shownEmail.includes('@'), true)
  assert.equal(modelSection.rows.some(row => row[0] === shownEmail), true)
  const visible = report.markdown.replaceAll('\\', '').replaceAll('<!-- -->', '')
  for (const address of [
    'www.workspace.example', 'owner@workspace.example', httpsProvider, httpProvider, shownEmail,
  ]) {
    assert.equal(report.markdown.includes(address), false, address)
    assert.equal(visible.includes(address), true, address)
  }
  assert.equal(/https?:\/\//.test(report.markdown), false)
  assert.equal(/(?<!\\)www\./.test(report.markdown), false)
})

test('copy and save write the escaped project report, not the workspace markup', async () => {
  const el = await boot('en', T.ProjectReportsPage, captured.report)
  const generate = [...el.querySelectorAll('button')].find(node => node.textContent === 'Generate report')
  await React.act(async () => generate.click())
  await flush(6)
  assert.equal(el.querySelector('img'), null)
  assert.equal(el.querySelector('a[href]'), null)
  const expected = T.projectReport(captured.report, 30, translatorFor(T.I18N, 'en')).markdown
  const copied = []
  os.writeClipboard = async text => { copied.push(text); return true }
  try {
    const copy = [...el.querySelectorAll('button')].find(node => node.textContent === 'Copy Markdown')
    await React.act(async () => copy.click())
    await flush(4)
  } finally {
    delete os.writeClipboard
  }
  const originalCreate = URL.createObjectURL
  const originalClick = dom.window.HTMLAnchorElement.prototype.click
  let blob, downloadedLink
  try {
    URL.createObjectURL = value => { blob = value; return 'blob:fixture' }
    dom.window.HTMLAnchorElement.prototype.click = function () { downloadedLink = this }
    const save = [...el.querySelectorAll('button')].find(node => node.textContent === 'Download Markdown')
    await React.act(async () => save.click())
    await flush(2)
  } finally {
    URL.createObjectURL = originalCreate
    dom.window.HTMLAnchorElement.prototype.click = originalClick
  }
  assert.ok(downloadedLink, 'download action clicked an anchor')
  assert.equal(downloadedLink.download, 'spendsense-projects-30d.md')
  const downloaded = await blob.text()
  assert.equal(copied.length, 1)
  assert.equal(copied[0], expected)
  assert.equal(downloaded, expected)
  assertEscapedMarkdown(copied[0], captured)
  assertEscapedMarkdown(downloaded, captured)
})

import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { loadPageHarness, translatorFor } from './render-harness.mjs'
import { usageTransport } from './usage-fixtures.mjs'

const h = await loadPageHarness({extraExports:"export { $testConnectionId, $testProfile } from '@hermes/plugin-sdk'"})
const {T, React, ReactDOMClient, QueryClientProvider, queryClient, i18nBackend, plugin, dom, flush, $testConnectionId, $testProfile} = h
const totals = {calls: 2, tokens: 3000, list_usd: .02, api_expenditure_usd: .01, api_expenditure_basis:'exact',
  cache_read_tokens:100, cache_write_tokens:0, cache_read_state:'reported', cache_write_state:'reported',
  economics:{api_equivalent_basis:'exact'}}
const sample = {ok:true, totals, projects:[{...totals,id:'a'.repeat(64),kind:'repository',path:'/synthetic/project'}],
  project_months:[{...totals,id:'a'.repeat(64),month:'2026-12'}], by_model:[], trend:{granularity:'day',buckets:[]}, window:{timezone:'UTC'}}
let projectFailure = false
const fallback = usageTransport({requiredContract:T.REQUIRED_BACKEND_CONTRACT})
plugin.register({rest:async path=>{if(String(path).startsWith('/projects?')) { if(projectFailure) throw new Error('offline'); return sample } return fallback(path)}, storage:{get:(_k,f)=>f,set(){},delete(){}}, register(){},registerMany(){},onDispose(){},onEvent:()=>()=>{},setTimeout:fn=>{const id=setTimeout(fn,0);return()=>clearTimeout(id)},setInterval:()=>()=>{},addEventListener:()=>()=>{},os:{},i18n:{register(){},t:k=>k}})
let root
async function boot(locale='en', component=T.ProjectsPage) {
  projectFailure = false; queryClient.clear(); $testConnectionId.set('gateway-a'); $testProfile.set('default')
  i18nBackend.t = translatorFor(T.I18N, locale); T.$projectSelection.set([]); T.$projectDays.set(30)
  const container=document.createElement('div');document.body.appendChild(container);root=ReactDOMClient.createRoot(container)
  await React.act(async()=>root.render(React.createElement(QueryClientProvider,{client:queryClient},React.createElement(component))))
  await flush(5);return container
}
test.afterEach(async()=>{if(root){await React.act(async()=>root.unmount());root=null}queryClient.clear()})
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

// node --test test/analytics.test.mjs — real plugin, SDK-only rendering double.
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import { pathToFileURL } from 'node:url'
import { test } from 'node:test'
const source = readFileSync(new URL('../desktop/plugin.js', import.meta.url), 'utf8')
const stub = `
const atom = value => ({ get: () => value, set: next => { value = next }, listen: () => () => {} })
const computed = (stores, cb) => {
  const list = Array.isArray(stores) ? stores : [stores]
  return { get: () => cb(...list.map(s => s.get())), listen: () => () => {} }
}
const gatewayActivationEpoch = () => globalThis.analyticsEpoch ?? 0
const host = globalThis.analyticsHost = { state: { profile: atom('default'), gateway: atom('connected'), connectionId: atom('local'), model: atom(''), focusedSessionId: atom(null), focusedStoredSessionId: atom(null), focusedSessionProfile: atom('default'), focusedUsage: atom(null) }, profileRoutes: async () => {
 (globalThis.analyticsRouteCalls ||= []).push('profileRoutes')
 return [{connectionId:'local',profile:'default'}]
}, request: async (method, params, timeout) => globalThis.__catalog ? globalThis.__catalog(method, params, timeout) : null }
const cn = (...xs) => xs.filter(Boolean).join(' ')
const jsx = (type, props, key) => ({type, props: props || {}, key}), jsxs = jsx
const Badge = 'badge', Button = 'button', Codicon = 'icon', SegmentedControl = 'segments', Tip = 'tip'
const useValue = store => { globalThis.analyticsSubscriptions?.push(store); return store.get() }
const useEffect = () => {}
const useRef = initial => ({ current: initial })
const usePluginI18n = () => (key, ...args) => { const entry = I18N[globalThis.analyticsLanguage || 'en'][key]; return typeof entry === 'function' ? entry(...args) : entry ?? key }
const useQuery = q => { globalThis.analyticsQueries.push(q); return globalThis.analyticsResponse || {isLoading:true} }
const queryCache = globalThis.analyticsCatalogueCache = new Map()
const queryClient = {
 fetchQuery: async q => {
   const data = await q.queryFn()
   queryCache.set(JSON.stringify(q.queryKey), { data, dataUpdatedAt: Date.now() })
   return data
 },
 getQueryState: key => queryCache.get(JSON.stringify(key)),
 getQueryData: key => queryCache.get(JSON.stringify(key))?.data,
}
`
const body = source.replace(/import \{[^}]*\} from '@hermes\/plugin-sdk'\n/, stub)
 .replace(/import \{[^}]*\} from 'react'\n/, '')
 .replace(/import \{ jsx, jsxs \} from 'react\/jsx-runtime'\n/, '')
const dir = mkdtempSync(join(tmpdir(), 'analytics-test-'))
const file = join(dir, 'plugin.mjs')
writeFileSync(file, body)
const { __test: T } = await import(pathToFileURL(file))
globalThis.analyticsQueries = []
function render(node) {
 if (node == null || typeof node !== 'object') return node
 if (Array.isArray(node)) return node.map(render)
 if (node.type === T.InfoTip) return {type:'info-tip',props:node.props}
 if (typeof node.type === 'function') return render(node.type(node.props))
 return {...node, props:{...node.props,children:render(node.props.children)}}
}
function nodes(node, predicate) {
 if (!node || typeof node !== 'object') return []
 if (Array.isArray(node)) return node.flatMap(x => nodes(x,predicate))
 return [...(predicate(node) ? [node] : []), ...nodes(node.props?.children,predicate)]
}
function text(node) {
 if (node == null || typeof node === 'boolean') return ''
 if (typeof node !== 'object') return String(node)
 if (Array.isArray(node)) return node.map(text).join(' ')
 return text(node.props.children)
}

test('top-N conserves priced subtotal, excludes unknown prices and exposes exact remainder', () => {
 assert.equal(typeof T.analyticsDistribution, 'function', 'distribution helper is exported')
 const rows = Array.from({length:9}, (_,i) => ({model:`m${i}`,provider:'p',tokens:100-i,list_usd:i === 8 ? null : 8-i,unpriced_tokens:i===8?92:0}))
 const result = T.analyticsDistribution(rows,'cost','model',6)
 assert.equal(result.total,36)
 assert.equal(result.items.length,7)
 assert.equal(result.items.reduce((s,x)=>s+x.value,0),36)
 assert.equal(result.items.at(-1).other,true)
 assert.deepEqual(result.remainder.map(x=>x.model),['m6','m7'])
 assert.equal(result.unpricedTokens,92)
 assert.equal(result.items.reduce((s,x)=>s+x.share,0),1)
 const tokens = T.analyticsDistribution(rows,'tokens','model',6)
 assert.equal(tokens.total,864)
 assert.equal(tokens.remainder.length,3)
 assert.deepEqual(T.analyticsDistribution([], 'cost','provider').items,[])
})

test('timestamp stacks use true elapsed time and preserve missing cost components as gaps', () => {
 assert.equal(typeof T.analyticsTrend, 'function', 'trend helper is exported')
 const rows = [
  {ts:'2026-10-29T00:00:00Z',input_tokens:3,output_tokens:2,cache_read_tokens:5,cache_write_tokens:1,cache_write_state:'reported',list_usd:9},
  {ts:'2026-10-29T01:00:00Z',input_tokens:0,output_tokens:4,cache_read_tokens:0,cache_write_tokens:0,list_usd:null},
  {ts:'2026-10-29T04:00:00Z',input_tokens:9,output_tokens:0,cache_read_tokens:0,cache_write_tokens:0,list_usd:0}
 ]
 const token = T.analyticsTrend(rows,'tokens')
 assert.deepEqual(token.points.map(p=>p.x),[0,.25,1])
 assert.deepEqual(token.points[0].values,[3,2,5,1])
 assert.equal(token.max,11)
 const cost = T.analyticsTrend(rows,'cost')
 assert.deepEqual(cost.points[0].values,null,'total dollars must not be fabricated into category costs')
 assert.equal(cost.points[1].total,null)
 assert.equal(cost.points[2].total,0)
 assert.equal(cost.stacked,false)
 assert.deepEqual(T.analyticsTrend([],'tokens').points,[])
 const composition = T.analyticsComposition({...rows[0], cache_write_state:'reported'})
 assert.equal(composition.reduce((s,r)=>s+r.value,0),11)
 assert.ok(composition.every(x=>Number.isFinite(x.share)))
})

test('all explorer columns sort deterministically, preserve negative savings and put nulls last', () => {
 assert.equal(typeof T.analyticsSort,'function','sort helper is exported')
 const rows = [
  {model:'b',provider:'z',calls:1,list_usd:null,cache_hit_rate:null,economics:{savings_usd:null}},
  {model:'a',provider:'y',calls:4,list_usd:0,cache_hit_rate:0,economics:{savings_usd:-2,savings_basis:'exact'}},
  {model:'c',provider:'x',calls:2,list_usd:5,cache_hit_rate:.8,economics:{savings_usd:3,savings_basis:'exact'}}
 ]
 assert.deepEqual(T.analyticsSort(rows,'list_usd','asc').map(r=>r.model),['a','c','b'])
 assert.deepEqual(T.analyticsSort(rows,'list_usd','desc').map(r=>r.model),['c','a','b'])
 assert.deepEqual(T.analyticsSort(rows,'savings','asc').map(r=>r.model),['a','c','b'])
 const unknown = {model:'z',provider:'p',economics:{savings_usd:99,savings_basis:'indeterminate'}}
 assert.deepEqual(T.analyticsSort([...rows,unknown],'savings','desc').slice(0,2).map(r=>r.model),['c','a'])
 assert.deepEqual(T.analyticsSort([...rows,unknown],'savings','asc').slice(0,2).map(r=>r.model),['a','c'])
 assert.deepEqual(T.analyticsSort(rows,'model','asc').map(r=>r.model),['a','b','c'])
 assert.deepEqual(T.analyticsSort(rows,'provider','asc').map(r=>r.model),['c','a','b'])
 assert.deepEqual(T.analyticsSort(rows,'calls','desc').map(r=>r.calls),[4,2,1])
 assert.deepEqual(rows.map(r=>r.model),['b','a','c'],'source never mutated')
 assert.equal(T.analyticsPricing({tokens:10,priced_tokens:0,unpriced_tokens:10,list_usd:null}),'Unpriced')
 assert.equal(T.analyticsPricing({tokens:10,priced_tokens:5,unpriced_tokens:5,list_usd:0}),'Partial · 50.0%')
 assert.equal(T.analyticsPricing({tokens:10,priced_tokens:10,unpriced_tokens:0,list_usd:0}),'Complete')
 assert.equal(T.analyticsPricing({tokens:0,calls:1,priced_tokens:0,unpriced_tokens:0,unpriced_calls:1,list_usd:null}),
  '1 call has no token usage; cost is unavailable.')
 assert.equal(T.analyticsPricing({tokens:0,calls:1,priced_tokens:0,unpriced_tokens:0,unpriced_calls:1,list_usd:null,
  pricing_gaps:{provider_not_recorded:1}}),'Provider unidentified · 1 call.')
 assert.equal(T.analyticsPricing({tokens:10,calls:2,priced_tokens:0,unpriced_tokens:10,unpriced_calls:2,list_usd:null,
  pricing_gaps:{call_failed:2}}),'2 calls failed; usage is counted but cost cannot be estimated.')
 assert.equal(T.analyticsPricing({tokens:10,calls:1,priced_tokens:0,unpriced_tokens:10,unpriced_calls:1,list_usd:null,
  pricing_gaps:{usage_missing:1}}),'1 call has no usage data.')
 assert.equal(T.analyticsPricing({tokens:10,calls:1,priced_tokens:0,unpriced_tokens:10,unpriced_calls:1,list_usd:null,
  pricing_gaps:{provider_not_in_catalogue:1}}),'No provider rate · 1 call.')
 assert.equal(T.analyticsPricing({tokens:10,priced_tokens:10,unpriced_tokens:0,list_usd:1,fallback_calls:2}),'Fallback rates · 2 calls')
 assert.equal(T.analyticsPricing({tokens:10,priced_tokens:5,unpriced_tokens:5,list_usd:1,fallback_calls:2}),'Partial · 50.0% · fallback rates')
})

test('exact AND filter state is scope-isolated and query identity includes every backend constraint', async () => {
 assert.equal(typeof T.analyticsInitialState,'function','filter state helper is exported')
 const initial = T.analyticsInitialState()
 let state = T.analyticsReduce(initial,{type:'filter',key:'surface',value:'telegram'})
 state = T.analyticsReduce(state,{type:'select',group:'model',row:{model:'org/model & v2',provider:'route/a'}})
 state = T.analyticsReduce(state,{type:'filter',key:'task',value:'aux'})
 assert.deepEqual(state.filters,{model:'org/model & v2',provider:'route/a',surface:'telegram',task:'aux',parent:'',scope:''})
 assert.deepEqual(initial.filters,{model:'',provider:'',surface:'',task:'',parent:'',scope:''})
 assert.deepEqual(T.analyticsReduce(state,{type:'select',group:'model',row:{other:true}}).filters,state.filters)
 const activeScope = T.analyticsScope('default','connected','local')
 const query = T.analyticsQuery(30,state.filters,activeScope)
 const paths=[]
 T.setRest(async path=>{paths.push(path);return {ok:true}})
 await query.queryFn()
 const url = new URL(paths[0],'http://test')
 assert.equal(url.pathname,'/analytics')
 assert.deepEqual(Object.fromEntries(url.searchParams),{days:'30',model:'org/model & v2',provider:'route/a',surface:'telegram',task:'aux'})
 assert.notDeepEqual(query.queryKey,T.analyticsQuery(30,state.filters,'connection-b/default/open/1').queryKey)
 assert.notDeepEqual(query.queryKey,T.analyticsQuery(7,state.filters,activeScope).queryKey)
 assert.notDeepEqual(query.queryKey,T.analyticsQuery(30,{...state.filters,task:''},activeScope).queryKey)
 assert.deepEqual(T.analyticsReduce(state,{type:'clear'}).filters,initial.filters)
 assert.equal(T.analyticsScope('p','open'),T.analyticsScope('p','open'))
})

test('taskbar Today uses the same one-day filtered analytics query as Usage', async () => {
 const scope=T.analyticsScope('default','connected','local')
 const filters={...T.analyticsInitialState().filters,model:'m6',surface:'telegram'}
 T.$analytics.set({[scope]:{...T.analyticsInitialState(),days:1,filters}})
 globalThis.analyticsQueries=[]
 page()
 const usageQuery=globalThis.analyticsQueries.find(query=>query.queryKey[1]==='analytics')
 assert.ok(usageQuery,'the Usage page queries analytics')

 const report={ok:true,totals:{list_usd:.949,unpriced_calls:1},
  window:{since_local:'2026-11-22T00:00:00+00:00',until_local:'2026-11-23T00:00:00+00:00',timezone:'Europe/London'}}
 globalThis.analyticsResponse={data:report,isLoading:false,isFetching:false}
 globalThis.analyticsQueries=[]
 const tree=render(T.Chip())
 const todayQuery=globalThis.analyticsQueries.find(query=>query.queryKey[1]==='analytics'&&query.queryKey[3]===1)
 assert.ok(todayQuery,'the taskbar queries the same analytics endpoint')
 assert.deepEqual(todayQuery.queryKey,usageQuery.queryKey,'period, scope, filters and source match Usage')
 const todayButton=nodes(tree,node=>node.type==='button'&&text(node).includes('Today · filtered'))[0]
 assert.ok(todayButton)
 assert.match(text(todayButton),/Today · filtered \$0\.949/,'rule 62: the taskbar figure renders bare')
 assert.doesNotMatch(text(todayButton),/Today · filtered \$0\.949\+/,'rule 62: no + suffix in the taskbar')
 assert.equal(T.desktopTodayAmount(report),'$0.949','the tooltip figure also remains unqualified')
 assert.match(tree.props.label,/Filtered Usage · 2026-11-22 → 2026-11-23 · Europe\/London · API-equivalent/)

 const previousRest=T.getRest()
 let requestedPath=''
 T.setRest(async path=>{requestedPath=path;return report})
 try { await todayQuery.queryFn() } finally { T.restoreRest(previousRest) }
 const params=new URLSearchParams(requestedPath.split('?')[1])
 assert.equal(requestedPath.split('?')[0],'/analytics')
 assert.equal(params.get('days'),'1')
 assert.equal(params.get('model'),'m6')
 assert.equal(params.get('surface'),'telegram')
 assert.equal(params.get('timezone'),null,'the server report owns the timezone used by both surfaces')

 globalThis.analyticsResponse={data:report,isLoading:false,isFetching:false,error:new Error('refresh failed')}
 globalThis.analyticsQueries=[]
 const staleTree=render(T.Chip())
 const staleButton=nodes(staleTree,node=>node.type==='button'&&text(node).includes('Today · filtered'))[0]
 assert.ok(staleButton)
 assert.equal(text(staleButton).trim(),'Today · filtered —','a failed refresh must not show the retained successful total')
 assert.match(staleTree.props.label,/Filtered Usage for today is unavailable/)
})

test('API-equivalent figures display recorded values without coverage qualifiers', () => {
 const value=(economics,extra={})=>T.analyticsListDisplay({list_usd:1.25,economics,...extra})
 assert.equal(value({api_equivalent_basis:'exact'}),'$1.25')
 assert.equal(value({api_equivalent_basis:'lower_bound'}),'$1.25')
 assert.equal(value({api_equivalent_basis:'upper_bound'}),'$1.25')
 assert.equal(value({api_equivalent_basis:'range',api_equivalent_usd_high:1.75}),'$1.25–$1.75')
 assert.equal(value({api_equivalent_basis:'range'}),'—','a missing range endpoint cannot be shown as a complete amount')
 assert.equal(value({api_equivalent_basis:'incomplete'}),'$1.25')
 assert.equal(value({api_equivalent_basis:'estimated'}),'$1.25')
 assert.equal(value({api_equivalent_basis:'exact'},{unpriced_calls:1}),'$1.25')
 assert.equal(value({}), '$1.25')
 const plain=(economics,extra={})=>T.analyticsListDisplay({list_usd:1.25,economics,...extra},true)
 assert.equal(plain({api_equivalent_basis:'exact'},{unpriced_calls:1}),'$1.25','rule 62: default figures render bare')
 assert.equal(plain({}), '$1.25', 'rule 62: an absent basis renders bare in the default view')
 assert.equal(plain({api_equivalent_basis:'lower_bound'}),'$1.25')
 assert.equal(plain({api_equivalent_basis:'range',api_equivalent_usd_high:1.75}),'$1.25–$1.75')
})

test('shared metric formatters never add coverage symbols in either locale', () => {
 // Also guard generated strings and translation literals, including encoded
 // spellings. Mathematical comments and the unrelated Value navigation icon
 // are not metric qualifiers.
 const forbidden=/[≥≈]|\\u(?:\{0*(?:2265|2248)\}|0*(?:2265|2248))|&#(?:x0*(?:2265|2248)|0*(?:8805|8776));?|&(?:ge|geq|greaterequal|approx|asymp|tildetilde);/i
 for (const spelling of ['≥', '≈', '\\u2265', '\\u{2248}', '&#8805;', '&#x2248;', '&ge;', '&GreaterEqual;', '&approx;', '&TildeTilde;']) {
  assert.match(spelling, forbidden)
 }
 const offenders=source.split('\n').map((line,index)=>({line,index:index+1}))
  .filter(({line})=>!/^\s*(?:\/\/|\/\*|\*)/.test(line))
  .filter(({line})=>!line.includes("const icons = { usage: '↗'"))
  // This expression removes legacy qualifiers from backend report strings.
  .filter(({line})=>!line.includes("value.replace(/^[≥≈]"))
  .filter(({line})=>forbidden.test(line))
 assert.deepEqual(offenders,[], 'display strings must not introduce encoded or literal qualifiers')
 for (const language of ['en', 'zh']) {
  const t=(key,...args)=>typeof T.I18N[language][key]==='function'
    ? T.I18N[language][key](...args) : T.I18N[language][key]
  for (const basis of ['exact','lower_bound','upper_bound']) {
   const values=[
    T.analyticsListDisplay({list_usd:1.25,economics:{api_equivalent_basis:basis},unpriced_calls:1}),
    T.analyticsSavingsDisplay({savings_usd:1.25,savings_basis:basis},t),
    T.readBenefitDisplay(t,{available:true,value:1.25,basis,partial:true}),
    T.savedDisplay(t,{savedBound:{kind:basis==='upper_bound'?'upper':'lower',value:1.25}}),
   ]
   for (const value of values) {
    assert.match(value,/1\.25/)
    assert.doesNotMatch(value,/[≥≤≈~+]/,`${language} ${basis}: ${value}`)
   }
  }
  const estimated = T.analyticsSavingsDisplay({savings_usd:1.25,savings_basis:'estimated'},t)
  assert.match(estimated,/1\.25/)
  assert.doesNotMatch(estimated,/[≥≤≈~+]/)
  if (language === 'en') assert.match(estimated,/assume the cache write price includes input/i)
 }
})

test('incomplete write coverage preserves observed tokens in charts and explorer', () => {
 for (const state of ['partial', 'unknown', 'reported']) {
  const row = {ts:'2026-11-01T05:00:00Z', input_tokens:120, output_tokens:15,
   cache_read_tokens:200, cache_write_tokens:300, cache_write_state:state}
  const point = T.analyticsTrend([row], 'tokens').points[0]
  assert.equal(point.values[3], 300, state)
  assert.equal(point.total, 635, state)
  const parts = T.analyticsComposition(row)
  assert.equal(parts.find(x=>x.id==='cache_write_tokens').value, 300, state)
  assert.equal(parts.reduce((sum,x)=>sum+x.value,0), 635, state)
  const explorer=render(T.AnalyticsExplorer({data:{by_model:[{...row,model:'fixture',provider:'fixture'}]},
   state:{sortKey:'tokens',sortDirection:'desc',columnMode:'all',showAllModels:false},dispatch:()=>{}}))
  assert.ok(nodes(explorer,n=>n.type==='span'&&n.props.title==='300').length, `${state}: explorer shows recorded writes`)
 }
 assert.equal(T.analyticsComposition({cache_write_tokens:0,cache_write_state:'unknown'}).find(x=>x.id==='cache_write_tokens').unknown,true)
 assert.equal(T.analyticsComposition({cache_write_tokens:0,cache_write_state:'reported'}).find(x=>x.id==='cache_write_tokens').unknown,false)
})

const metric = (i=0) => ({tokens:10000-i*100,calls:12-i,input_tokens:2000,output_tokens:1000,cache_read_tokens:6000-i*100,cache_write_tokens:1000,cache_write_state:'reported',
 list_usd:i===8?null:10-i,priced_tokens:i===8?0:10000-i*100,unpriced_tokens:i===8?9200:0,coverage:i===8?0:1,
 cache_hit_rate:i===8?null:.6-i*.03,cache_known_calls:8,cache_unknown_calls:4,cache_coverage:.66,billed_usd:0,billed_complete:false,
 economics:{uncached_usd:12-i,cached_usd:8-i,savings_usd:i===7?-1:4,coverage:.8,covered_tokens:8000,covered_calls:8,excluded_calls:4,
  api_equivalent_basis:'exact',api_equivalent_usd_high:null}})
const fixture = {ok:true,window:{since:'2026-10-01T00:00:00Z',until:'2026-10-30T00:00:00Z',days:30,timezone:'UTC'},
 totals:{...metric(),unpriced_tokens:1000,priced_tokens:9000,coverage:.9},economics:metric().economics,
 options:{models:[{model:'m0',provider:'p0'}],providers:['p0','p1'],surfaces:['telegram','cli'],tasks:['main','aux']},
 by_model:Array.from({length:9},(_,i)=>({model:`m${i}`,provider:`p${i%2}`,...metric(i)})),
 by_route:[{provider:'p0',...metric()}],trend:{granularity:'day',buckets:[{ts:'2026-10-01T00:00:00Z',...metric()},{ts:'2026-10-03T00:00:00Z',...metric(1)}]},
 recording:{since:'2026-10-01T00:00:00Z',last:'2026-10-29T12:00:00Z',calls:10},notes:['Recorded calls only.']}
function page(data=fixture,extra={},props={}) {
 globalThis.analyticsResponse = {data,isLoading:false,isFetching:false,refetch:()=>{globalThis.analyticsRefetch=(globalThis.analyticsRefetch||0)+1},...extra}
 return render(T.AnalyticsPage(props))
}
test('Usage and taskbar share the backend valuation bound', () => {
 T.$analytics.set({})
 globalThis.analyticsLanguage='en'
 const data={...fixture,totals:{...fixture.totals,list_usd:1.25,unpriced_tokens:0,unpriced_calls:0,
  economics:{...fixture.totals.economics,api_equivalent_basis:'range',api_equivalent_usd_high:1.75}}}
 const usage=page(data)
 const usageAmount=nodes(usage,node=>node.type==='div'&&String(node.props.className||'').split(/\s+/).includes('wm-kpi-figure'))[0]
 assert.equal(text(usageAmount),'$1.25–$1.75')
 globalThis.analyticsQueries=[]
 const chip=render(T.Chip())
 const today=nodes(chip,node=>node.type==='button'&&text(node).includes('Today'))[0]
 assert.ok(today)
 assert.ok(text(today).includes('$1.25–$1.75'))
})
function button(tree,label) { return nodes(tree,n=>n.type==='button' && (n.props['aria-label']===label || text(n)===label))[0] }

test('analytics cache coverage uses the selected language', () => {
 globalThis.analyticsLanguage = 'zh'
 const view = page({...fixture, totals:{...fixture.totals, cache_prompt_coverage:.75}})
 assert.match(text(view), /加权缓存命中率/)
 assert.match(text(view), /提示词令牌覆盖率 75\.0%/)
 assert.match(text(view), /基于已记录的缓存活动/)
 const unavailable = page({...fixture, totals:{...fixture.totals, cache_prompt_coverage:null}})
 assert.match(text(unavailable), /提示词覆盖率不可用/)
 globalThis.analyticsLanguage = 'en'
 const english = page({...fixture, totals:{...fixture.totals, cache_prompt_coverage:.75}})
 assert.match(text(english), /75\.0% of prompt tokens covered/)
})

test('usage header follows the selected language', () => {
  globalThis.analyticsLanguage = 'zh'
  try {
    const view = text(page())
    assert.match(view, /用量分析/)
    assert.match(view, /后端调用 · default · 所有来源/)
    assert.match(view, new RegExp(T.I18N.zh.usageMethodFaqLink.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')))
    assert.match(view, /↻ 刷新/)
    assert.match(view, /此桌面/)
    assert.doesNotMatch(view, /× 关闭/, 'the redundant header Close is gone; Esc and tabs navigate')
  } finally {
    globalThis.analyticsLanguage = 'en'
  }
  const english = text(page())
  assert.match(english, /Usage analytics/)
  assert.match(english, /Backend calls · default · all surfaces/)
  assert.match(english, new RegExp(T.I18N.en.usageMethodFaqLink.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')))
  assert.doesNotMatch(english, /× Close/, 'the redundant header Close is gone; Esc and tabs navigate')
  assert.equal(T.I18N.en.usageCurrentProfile, 'current profile')
  assert.equal(T.I18N.zh.usageCurrentProfile, '当前配置文件')
})

test('/rates unavailability falls back to the bundled snapshot', () => {
 const hit = T.resolveRates({model: 'deepseek/deepseek-v4.1-flash', provider: 'commandcode', payload: null, remembered: {}})
 assert.ok(hit.rates, 'bundled rates still price the call when the backend is down')
 assert.notEqual(hit.origin, 'backend')
 assert.notEqual(hit.origin, 'none')
})

test('billing save sends an object body through the Desktop REST contract', async () => {
 const calls = []
 const transport = async (path, opts) => { calls.push({ path, opts }); return { ok: true } }
 const payload = T.profilePayload({ id: 'goat', kind: 'custom', account: 'GOAT', rate_input: '1', rate_output: '2' })
 await T.billingWrite('PUT', '/billing/profiles/goat', payload, transport)
 const [call] = calls
 assert.equal(call.path, '/billing/profiles/goat')
 assert.equal(call.opts.method, 'PUT')
 assert.equal(typeof call.opts.body, 'object', 'body must be an object, not a JSON string')
 assert.equal(call.opts.body.id, 'goat')
 assert.equal(call.opts.headers, undefined, 'the bridge sets headers, not the plugin')
})

test('billing errors stay concise and never dump validation JSON', () => {
 assert.match(T.billingErrorMessage(new Error('Input should be a valid dictionary')), /not valid/i)
 assert.match(T.billingErrorMessage(new Error('conflict: stale revision')), /changed since/i)
 assert.match(T.billingErrorMessage(new Error('401 Unauthorized')), /sign in again/i)
 const raw = T.billingErrorMessage(new Error('{"detail":[{"msg":"Input should be a valid dictionary"}]}'))
 assert.doesNotMatch(raw, /[\[\]{}]|"msg"|valid dictionary/i)
})

test('billing presentation modes change the visible figures and overrides persist', () => {
 const rows = T.billingEvidence({evidence: {provider_reported: {usd: 1, basis: 'confirmed'},
   api_equivalent: {usd: 2, basis: 'estimated'}, credits_consumed: {usd: 3, basis: 'inferred'},
   incremental_cash: {usd: 4, basis: 'inferred'}, subscription_fee: {usd: 5, basis: 'profile'}}})
 assert.deepEqual(T.evidenceForMode(rows, 'spend').map(r => r.key), ['provider_reported', 'incremental_cash', 'subscription_fee'])
 assert.deepEqual(T.evidenceForMode(rows, 'api').map(r => r.key), ['api_equivalent'])
 assert.equal(T.evidenceForMode(rows, 'both').length, 5)
 assert.equal(T.evidenceForMode(rows, 'accounting').length, 5)
 T.$billingPresentation.set('spend')
 T.$billingPresentation.set('both')
})

test('custom rate overrides and account labels persist in the payload', () => {
 const payload = T.profilePayload({id: 'goat', kind: 'custom', account: 'GOAT', rate_input: '1.5',
   rate_output: '3', rate_cache: '0.15', effective_from: '2026-10-01', cycle_day: 5})
 assert.equal(payload.account, 'GOAT')
 assert.deepEqual(payload.rate_override, {input: 1.5, output: 3, cache_read: 0.15})
 assert.deepEqual(payload.billing_cycle, {day: 5})
 assert.equal(T.profileDraftErrors({id: 'goat', provider: 'example', kind: 'custom'}).length, 0)
 assert.equal(T.billingNumberStep({type:'number'}),'any')
 assert.equal(T.billingNumberStep({type:'number',step:'1'}),'1')
})

test('insights name the driver, cache verdict and delegated share from existing data', () => {
 const data={totals:{list_usd:10,tokens:100},by_model:[{model:'m1',provider:'p1',list_usd:6},{model:'m2',provider:'p2',list_usd:4}],
   economics:{savings_usd:-1,savings_basis:'exact',coverage:.5},by_scope:[{scope:'subagent',tokens:40,calls:3}]}
 const found=T.analyticsInsights(data)
 assert.deepEqual(found.map(i=>i.label),['Biggest driver','Cache verdict','Delegated work'])
 assert.match(found[0].text,/M1 via p1 is 60\.0%/)
 assert.match(found[1].text,/writes cost/)
 data.economics = { savings_usd: -1, savings_usd_high: 1, savings_basis: 'range' }
 assert.match(T.analyticsInsights(data)[1].text, /direction is uncertain/)
 assert.equal(T.deltaText(.125),'▲ 12.5% vs previous period')
 assert.equal(T.deltaText(null),null)
 assert.match(T.analyticsExplorerCsv([{model:'=m',provider:'p',calls:2,tokens:100,list_usd:4,per_call:2,per_million:40000,cache_hit_rate:.5}]),/usd_per_call/)
})

test('usage dashboard panels follow the selected language', () => {
  globalThis.analyticsLanguage = 'zh'
  try {
    const view = text(page({...fixture, totals: {...fixture.totals, calls: 0}}))
    assert.match(view, /用量分布/)
    assert.match(view, /用量趋势/)
    assert.match(view, /委派操作/)
    assert.match(view, /缓存性能/)
    assert.match(view, /令牌构成/)
    assert.match(view, /模型浏览器/)
    assert.match(view, /缓存经济/)
    assert.match(view, /本期未记录后端调用/)
    assert.match(view, /历史基线与对账/)
  } finally {
    globalThis.analyticsLanguage = 'en'
  }
})

test('analytics pricing, insights and deltas follow the chosen language', () => {
  const translator = language => (key, ...args) => {
    const entry = T.I18N[language][key]
    return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  const zhT = translator('zh')
  assert.equal(T.analyticsPricing({ tokens: 10, priced_tokens: 5, unpriced_tokens: 5, list_usd: 1 }, zhT), '部分 · 50.0%')
  assert.equal(T.analyticsPricing({ tokens: 10, priced_tokens: 10, unpriced_tokens: 0, list_usd: 1, fallback_calls: 2 }, zhT),
    '回退单价 · 2 次调用')
  assert.equal(T.deltaText(.125, zhT), '▲ 12.5%（较上一周期）')
  assert.equal(T.deltaText(null, zhT), null)
  const data = { totals: { list_usd: 10, tokens: 100 }, by_model: [{ model: 'm1', provider: 'p1', list_usd: 6 }],
    economics: { savings_usd: -1, savings_basis: 'exact', coverage: .5 }, by_scope: [{ scope: 'subagent', tokens: 40, calls: 3 }] }
  const found = T.analyticsInsights(data, zhT)
  assert.deepEqual(found.map(i => i.label), ['最大驱动', '缓存结论', '委派工作'])
  assert.match(found[0].text, /M1 经 p1/)
  const parts = T.analyticsComposition({ input_tokens: 1, output_tokens: 2, cache_read_tokens: 3, cache_write_tokens: 4 }, zhT)
  assert.deepEqual(parts.map(p => p.label), ['输入', '输出', '缓存读取', '缓存写入'])
  const dist = T.analyticsDistribution([{ model: '', provider: '', tokens: 10, list_usd: 1 }], 'cost', 'model', 6, zhT)
  assert.equal(dist.items[0].label, '未知模型')
})

test('model labels read naturally while retaining the exact route for filtering', () => {
 const row={model:'anthropic/claude-opus-4-6',provider:'anthropic',calls:2,tokens:1200,input_tokens:600,
  output_tokens:400,cache_read_tokens:150,cache_write_tokens:50,list_usd:.42,priced_tokens:1200,
  unpriced_tokens:0,priced_calls:2,unpriced_calls:0,cache_hit_rate:.1875}
 assert.equal(T.analyticsDistribution([row],'cost','model').items[0].label,'Claude Opus 4.6')

 const actions=[]
 const distribution=render(T.AnalyticsDistribution({data:{by_model:[row],by_route:[row]},
  state:{distributionMetric:'cost',grouping:'model',otherOpen:false},dispatch:action=>actions.push(action)}))
 const legend=nodes(distribution,n=>n.type==='button'&&n.props.className==='wm-legendrow')[0]
 assert.match(legend.props['aria-label'],/Claude Opus 4\.6 \(anthropic\/claude-opus-4-6\)/)
 assert.match(legend.props.title,/anthropic\/claude-opus-4-6/)
 legend.props.onClick()
 assert.equal(actions.at(-1).row.model,'anthropic/claude-opus-4-6','selection keeps the raw route id')

 const explorer=render(T.AnalyticsExplorer({data:{by_model:[row]},
  state:{sortKey:'list_usd',sortDirection:'desc',columnMode:'core',showAllModels:false},dispatch:action=>actions.push(action)}))
 const model=nodes(explorer,n=>n.type==='button'&&n.props.className==='wm-modelbutton')[0]
 assert.equal(text(model),'Claude Opus 4.6')
 assert.match(model.props['aria-label'],/anthropic\/claude-opus-4-6/)
 assert.match(model.props.title,/anthropic\/claude-opus-4-6/)
 model.props.onClick()
 assert.equal(actions.at(-1).row.model,'anthropic/claude-opus-4-6','Explorer filters the exact route id')
 assert.equal(actions.at(-1).row.provider,'anthropic')
 const allColumns=render(T.AnalyticsExplorer({data:{by_model:[row]},
  state:{sortKey:'list_usd',sortDirection:'desc',columnMode:'all',showAllModels:false},dispatch:()=>{}}))
 assert.equal(nodes(allColumns,n=>n.type==='th').length,T.ANALYTICS_COLUMNS.length,
  'advanced model metrics remain available in the All columns view')
})

test('Data coverage explains separate token and call denominators, reasons and exact affected routes in EN/ZH',()=>{
 const data={window:{days:30},totals:{tokens:1000,priced_tokens:700,unpriced_tokens:300,calls:6,
   priced_calls:3,unpriced_calls:3,pricing_gaps:{call_failed:1,usage_missing:1,provider_not_recorded:1,
     provider_not_in_catalogue:1,model_not_in_catalogue:1,price_evidence_missing:1}},
  economics:{excluded_calls:4,gap_reasons:{call_failed:1,usage_missing:1,provider_unidentified:1,
    cache_provenance_unknown:1,provider_price_catalogue_missing:1,rate_unavailable:1,missing_cache_read_rate:1}},
  by_model:[{model:'anthropic/claude-opus-4-6',provider:'anthropic',unpriced_tokens:200,unpriced_calls:2,
    tokens:500,calls:3},{model:'x-provider/custom-route',provider:'x-provider',unpriced_tokens:100,unpriced_calls:1,
    tokens:500,calls:3}]}
 const actions=[]
 globalThis.analyticsLanguage='en'
 const english=render(T.AnalyticsCoverageSummary({data,dispatch:action=>actions.push(action)}))
 const enText=text(english)
 assert.match(enText,/Data coverage/)
 assert.match(enText,/70\.0% of tokens priced \(700 of 1,000\)/)
 assert.match(enText,/3 of 6 calls priced; 3 incomplete/)
 assert.match(enText,/Provider charges are not recorded/)
 assert.match(enText,/1 call failed; usage is counted but cost cannot be estimated/)
 assert.match(enText,/1 call has no token data/)
 assert.match(enText,/1 call has no identified provider/)
 assert.match(enText,/1 call has no published provider rate/)
 assert.match(enText,/1 call has no published model rate/)
 assert.match(enText,/1 call has no matching rate evidence/)
 assert.match(enText,/1 call has no usable rate/)
 assert.match(enText,/cache-read rate/)
 assert.match(enText,/Claude Opus 4\.6/)
 const detail=nodes(english,n=>n.type==='details')[0]
 assert.ok(detail&&!detail.props.open,'technical reasons remain in one collapsed disclosure')
 const route=nodes(english,n=>n.type==='button'&&n.props.className==='wm-coverageroute')[0]
 assert.match(route.props['aria-label'],/anthropic\/claude-opus-4-6/)
 route.props.onClick()
 assert.equal(actions[0].row.model,'anthropic/claude-opus-4-6')
 assert.equal(actions[0].row.provider,'anthropic')

 try {
  globalThis.analyticsLanguage='zh'
  const chinese=render(T.AnalyticsCoverageSummary({data,dispatch:()=>{}}))
  const zhText=text(chinese)
  assert.match(zhText,/数据覆盖/)
  assert.match(zhText,/700\/1,000/)
  assert.match(zhText,/6 次调用中 3 次已定价，3 次不完整/)
  assert.match(zhText,/未记录供应商实际费用/)
  assert.match(zhText,/1 次调用失败，用量已统计，但无法估算其成本/)
  assert.match(zhText,/没有令牌数据/)
  assert.match(zhText,/没有已识别的供应商/)
  assert.match(zhText,/没有可用单价/)
  assert.match(zhText,/缺少缓存读取单价/)
  assert.match(zhText,/Claude Opus 4\.6/)
 } finally { globalThis.analyticsLanguage='en' }
})

test('dashboard renders three SVG analytics, honest pricing/billing/cache coverage and a sortable explorer', () => {
 assert.equal(typeof T.AnalyticsPage,'function','analytics page is exported')
 T.$analytics.set({})
 const tree=page()
 for(const title of ['Usage analytics','API-equivalent','Cache-read benefit','Tokens','Calls','Model Explorer','Cache economics']) assert.ok(text(tree).includes(title),title)
 const summary=nodes(tree,n=>n.type==='div'&&String(n.props.className||'').split(/\s+/).includes('wm-usage-summary'))[0]
 assert.ok(summary,'the Usage summary renders')
 const summaryStats=nodes(summary,n=>n.type==='article'&&String(n.props.className||'').split(/\s+/).includes('wm-kpi'))
 assert.equal(summaryStats.length,4,'the normal summary has four figures')
 assert.ok(text(summaryStats[0]).includes('API-equivalent'))
 assert.ok(text(summaryStats[1]).includes('Cache-read benefit'))
 assert.ok(text(summaryStats[2]).includes('Tokens'))
 assert.ok(text(summaryStats[3]).includes('Calls'))
 assert.doesNotMatch(text(summary),/Theoretical net savings|Pricing coverage|Weighted cache hit/,
  'the primary figures omit secondary estimates and coverage copy')
 assert.equal(summary.props.role,'group')
 assert.equal(summary.props['aria-label'],'Usage summary')
 const coverageHead=nodes(tree,n=>n.type==='div'&&n.props.className==='wm-coveragehead')[0]
 assert.ok(coverageHead,'the coverage header renders')
 assert.equal(nodes(coverageHead,n=>String(n.props.className||'').split(/\s+/).includes('wm-badge')).length,0,
  'rule 62: no certainty badge on the coverage header')
 assert.ok(text(tree).includes('Billing classification'))
 assert.ok(text(tree).includes('Provider charges are not recorded'))
 assert.equal(nodes(tree,n=>n.type==='svg' && !!n.props['data-chart']).length,3,'distribution is bars; trend, ranking and composition stay SVG')
 assert.equal(nodes(tree,n=>n.type==='section').length,7,'charts, delegation, explorer, economics')
 assert.ok(text(tree).includes('Delegated operations'))
 assert.equal(nodes(tree,n=>n.type==='th').length,7,'the readable core view keeps key route and usage columns')
 const labels=nodes(tree,n=>n.type==='th').map(text)
 for(const label of ['Model','Provider','Calls','Tokens','Cache %','API cost','Pricing']) assert.ok(labels.some(value=>value.includes(label)),label)
 assert.ok(text(tree).includes('Reasoning is already included in output'))
 assert.equal(nodes(tree,n=>n.type==='details' && String(n.props.className||'').split(/\s+/).includes('wm-nerd-mode')).length,0,
  'rule 62: no single disclosure buries the sections')
 assert.ok(nodes(tree,n=>n.type==='details' && String(n.props.className||'').split(/\s+/).includes('wm-baseline')).some(n=>!n.props.open),
  'the historical baseline stays collapsed')
 assert.equal(nodes(tree,n=>n.type==='div'&&n.props.className==='wm-coverage'&&n.props.role==='region').length,1,
  'the page presents one Data coverage summary')
 assert.ok(nodes(tree,n=>n.type==='th').every(n=>!!n.props['aria-sort']))
 assert.equal(nodes(tree,n=>n.type==='select').length,7)
 assert.ok(nodes(tree,n=>n.type==='svg').every(n=>!!n.props.viewBox))
 const scope=T.analyticsScope('default','connected')
 button(tree,'Distribution Tokens').props.onClick()
 assert.equal(T.$analytics.get()[scope].distributionMetric,'tokens')
 button(page(),'Distribution by Provider').props.onClick()
 assert.equal(T.$analytics.get()[scope].grouping,'provider')
 const select=nodes(page(),n=>n.type==='select' && n.props['aria-label']==='Surface filter')[0]
 select.props.onChange({target:{value:'telegram'}})
 const q=globalThis.analyticsQueries.at(-1)
 assert.ok(q.queryKey.includes('analytics'))
 page()
 assert.ok(globalThis.analyticsQueries.at(-1).queryKey.includes('telegram'))
 button(page(),'Clear filters').props.onClick()
 assert.deepEqual(T.$analytics.get()[scope].filters,T.analyticsInitialState().filters)
})

test('legend exact-selection, Other inspection, sorting and keyboard chart details are wired', () => {
 assert.equal(typeof T.AnalyticsPage,'function','analytics page is exported')
 const initial={...T.analyticsInitialState(),distributionMetric:'cost'}
 T.$analytics.set({[T.analyticsScope('default','connected')]:initial})
 const scope=T.analyticsScope('default','connected')
 let tree=page()
 button(tree,'Inspect Other models · $7.00').props.onClick()
 assert.equal(T.$analytics.get()[scope].otherOpen,true)
 assert.deepEqual(T.$analytics.get()[scope].filters,T.analyticsInitialState().filters)
 tree=page()
 assert.ok(text(tree).includes('Remainder · 2 models'))
 button(tree,'Filter M6 (m6) via p0 · $4.00').props.onClick()
 assert.deepEqual(T.$analytics.get()[scope].filters,{model:'m6',provider:'p0',surface:'',task:'',parent:'',scope:''})
 button(page(),'Sort by Calls').props.onClick()
 assert.equal(T.$analytics.get()[scope].sortKey,'calls')
 button(page(),'Trend Cost').props.onClick()
 assert.equal(T.$analytics.get()[scope].trendMetric,'cost')
 button(page(),'Composition Doughnut').props.onClick()
 assert.equal(T.$analytics.get()[scope].compositionMode,'doughnut')
 tree=page()
 const point=nodes(tree,n=>n.props?.['data-trend-point']===0)[0]
 point.props.onKeyDown({key:'Enter',preventDefault(){}})
 assert.equal(T.$analytics.get()[scope].trendIndex,0)
 assert.ok(text(page()).includes('2026-10-01'))
 button(page(),'Select Cache read composition').props.onClick()
 assert.equal(T.$analytics.get()[scope].compositionFocus,'cache_read_tokens')
})

test('usage sections number 01–07 and group four core figures in one accessible summary', () => {
 T.$analytics.set({})
 const tree=page()
 assert.deepEqual(nodes(tree,n=>n.type==='span' && n.props.className==='wm-number').map(text).sort(),
   ['01','02','03','04','05','06','07'])
 const summaries=nodes(tree,n=>n.type==='div'&&String(n.props.className||'').split(/\s+/).includes('wm-usage-summary'))
 assert.equal(summaries.length,1)
 assert.equal(summaries[0].props.role,'group')
 assert.equal(summaries[0].props['aria-label'],'Usage summary')
 const stats=nodes(summaries[0],n=>n.type==='article'&&String(n.props.className||'').split(/\s+/).includes('wm-kpi'))
 assert.equal(stats.length,4)
 assert.ok(text(stats[0]).includes('API-equivalent'))
 assert.ok(text(stats[1]).includes('Cache-read benefit'))
 assert.ok(text(stats[2]).includes('Tokens'))
 assert.ok(text(stats[3]).includes('Calls'))
})

test('token streams keep four distinct colours with a dedicated theme-aware cache-read', () => {
 const streams=T.TOKEN_STREAMS
 assert.equal(streams.length,4)
 const colours=streams.map(([, ,colour])=>colour)
 assert.equal(new Set(colours).size,4,'input, output, read and write stay distinct')
 const read=streams.find(([key])=>key==='cache_read_tokens')[2]
 assert.notEqual(read,'var(--ui-warning)','cache-read no longer borrows the raw attention token')
 assert.equal(read, T.CHART_COLORS[2], 'cache read keeps the WP34 theme-aware contrast blend')
 assert.equal(T.CHART_COLORS.length,8,'model distribution has a broader categorical palette')
 assert.equal(new Set(T.CHART_COLORS).size,8,'all categorical series have distinct colour recipes')
})

test('advanced filters stay available behind a disclosure that counts active slices', () => {
 T.$analytics.set({})
 let tree=page()
 assert.equal(nodes(tree,n=>n.type==='select').length,7,'all seven filters still render')
 const details=nodes(tree,n=>n.type==='details' && n.props['data-filters-advanced']!==undefined)[0]
 assert.ok(details,'advanced filters disclose')
 assert.equal(text(nodes(details,n=>n.type==='summary')[0]),'Advanced filters')
 assert.equal(nodes(details,n=>n.type==='select').length,4,'surface, task, parent and scope hide by default')
 const scope=T.analyticsScope('default','connected','local')
 T.$analytics.set({[scope]:{...T.analyticsInitialState(),filters:{...T.analyticsInitialState().filters,surface:'telegram',scope:'subagent'}}})
 tree=page()
 const open=nodes(tree,n=>n.type==='details' && n.props['data-filters-advanced']!==undefined)[0]
 assert.equal(text(nodes(open,n=>n.type==='summary')[0]),'Advanced filters · 2 active')
 assert.ok(text(tree).includes('surface: telegram ×'),'active advanced filters still surface as chips')
})

test('chart hover and focus surfaces carry exact values, not rounded ones', () => {
 T.$analytics.set({})
 const scope=T.analyticsScope('default','connected','local')
 T.$analytics.set({[scope]:{...T.analyticsInitialState(),distributionMetric:'cost',trendIndex:0}})
 const tree=page()
 const detail=nodes(tree,n=>n.type==='div' && n.props.className==='wm-chartdetail')[0]
 assert.ok(text(detail).includes('10,000'),'trend detail shows the exact point total')
 assert.ok(text(detail).includes('6,000'),'trend detail shows exact stream counts')
 const legend=nodes(tree,n=>n.type==='button' && String(n.props['aria-label'] || '').startsWith('Filter M0 (m0) via p0'))[0]
 assert.equal(legend.props['aria-label'],'Filter M0 (m0) via p0 · $10.00')
 assert.ok(legend.props.title.includes('$10.00'),'legend hover title carries the exact figure')
 const rankRow=nodes(tree,n=>typeof n.props?.['aria-label']==='string' && n.props['aria-label'].startsWith('Filter M0 (m0) via p0;'))[0]
 assert.ok(rankRow.props['aria-label'].includes('6,000'),'ranking label carries exact read tokens')
 const keyButton=nodes(tree,n=>n.type==='button' && n.props['aria-label']==='Select Input composition')[0]
 assert.ok(keyButton.props.title.includes('2,000'),'composition key hover carries the exact count')
 assert.equal(typeof keyButton.props.onFocus,'function','composition key reveals exact values on focus')
 T.$analytics.set({[scope]:{...T.analyticsInitialState(),trendIndex:0,compositionMode:'doughnut'}})
 const donut=nodes(page(),n=>n.type==='svg' && n.props['data-chart']==='composition')[0]
 const segment=nodes(donut,n=>n.type==='circle' && n.props.role==='button')[0]
 assert.ok(text(nodes(segment,n=>n.type==='title')[0]).includes('2,000'),'doughnut hover carries the exact count')
 assert.ok(segment.props['aria-label'].includes('2,000'),'doughnut focus label carries the exact count')
})

test('compact composition chart keeps its selected detail available to keyboard users', () => {
 globalThis.analyticsLanguage='en'
 const tree=render(T.AnalyticsComposition({data:fixture,state:{...T.analyticsInitialState(),compositionFocus:'input_tokens'},dispatch:()=>{}}))
 const detail=nodes(tree,node=>node.type==='div'&&node.props.className==='wm-chartdetail'&&node.props['aria-live']==='polite')[0]
 assert.ok(detail,'the compact composition panel retains its live detail region')
 assert.match(text(detail),/Input.*2,000/)
 assert.equal(nodes(tree,node=>node.type==='div'&&node.props.className==='wm-footnote').length,0,
  'static compact panel footnotes remain hidden')
})

test('legend focus swaps the visible value to exact', () => {
 T.$analytics.set({})
 const scope=T.analyticsScope('default','connected','local')
 T.$analytics.set({[scope]:{...T.analyticsInitialState(),distributionMetric:'tokens'}})
 const tree=page()
 const row=nodes(tree,n=>n.type==='button' && String(n.props['aria-label']||'').startsWith('Filter M0 (m0) via p0'))[0]
 assert.equal(text(nodes(row,n=>n.type==='span' && n.props.className==='wm-approx')[0]),'10.0k')
 assert.equal(text(nodes(row,n=>n.type==='span' && n.props.className==='wm-exact')[0]),'10,000')
 const css=T.ANALYTICS_CSS
 assert.ok(css.includes('.wm-legendrow .wm-exact{display:none}'),'exact stays hidden until focus')
 assert.ok(css.includes('.wm-legendrow:focus-visible .wm-exact{display:inline}'),'focus reveals the exact value')
 assert.ok(css.includes('.wm-legendrow:focus-visible .wm-approx{display:none}'),'focus hides the rounded value')
})

test('the pinned explorer column cannot leak onto other tabs tables', () => {
 const css=T.ANALYTICS_CSS
 assert.ok(css.includes('.wm-tablewrap td:first-child{position:sticky'),'explorer pins its model column')
 assert.ok(!css.includes('.wm-analytics td:first-child{position:sticky'),'no page-wide first-column pinning')
 assert.ok(!css.includes('.wm-analytics th:first-child{left:0'),'no page-wide corner cell rule')
})

test('error, retry, loading and no-results remain actionable without invented zero totals', () => {
 assert.equal(typeof T.AnalyticsPage,'function','analytics page is exported')
 T.$analytics.set({})
 const failed=page(undefined,{data:undefined,error:new Error('offline')})
 assert.ok(text(failed).includes('Usage data could not be read or processed'))
 assert.ok(!text(failed).includes('offline'))
 button(failed,'Retry analytics').props.onClick()
 assert.equal(globalThis.analyticsRefetch,1)
 assert.ok(button(failed,'Use this desktop’s ledger'))
 assert.ok(text(page(undefined,{data:undefined,isLoading:true})).includes('Reading timestamped calls'))
 assert.ok(text(page(undefined,{data:undefined,isLoading:false})).includes('Usage data is not available for this profile yet'))
 const empty=page({...fixture,totals:{tokens:0,calls:0},by_model:[],by_route:[],trend:{buckets:[]}})
 assert.ok(text(empty).includes('No backend calls recorded for this period'))
 assert.equal(nodes(empty,n=>n.props?.role==='status').length,1)
 assert.ok(!text(empty).includes('NaN'))
 const unknown=page({...fixture,totals:{...metric(),list_usd:null,priced_tokens:0,unpriced_tokens:10000,cache_hit_rate:null,billed_usd:null,economics:{savings_usd:null}},economics:{savings_usd:null}})
 assert.ok(text(unknown).includes('Unpriced'))
 assert.ok(!text(unknown).includes('NaN'))
})

test('product Usage keeps one aligned shell and explains an empty period', () => {
 T.$view.set('all')
 const empty=page({...fixture,totals:{tokens:0,calls:0},by_model:[],by_route:[],trend:{buckets:[]}}, {}, {productPage:true})
 const roots=nodes(empty,n=>n.type==='div' && String(n.props?.className || '').split(/\s+/).includes('wm-analytics'))
 assert.equal(roots.length,1,'product Usage has one full-height scroll root')
 assert.ok(String(roots[0].props.className).split(/\s+/).includes('wm-product'))
 assert.equal(nodes(empty,n=>n.props?.role==='tablist' && n.props?.['aria-label']==='SpendSense sections').length,1)
 assert.ok(text(empty).includes('This report covers backend analytics'))
 button(empty,'Show Desktop-recorded usage').props.onClick()
 assert.equal(T.$view.get(),'desktop','the empty-state action opens the separate local ledger')
 T.$view.set('all')
})

test('remainder percentages retain their share of the whole, not just the remainder', () => {
 const result=T.analyticsDistribution(Array.from({length:8},(_,i)=>({model:`m${i}`,provider:'p',tokens:8-i})),'tokens','model',6)
 assert.equal(result.remainder[0].share,2/36)
 assert.equal(result.remainder[1].share,1/36)
})

test('rendering selected filters does not mutate React Query option arrays', () => {
 const options={models:Object.freeze([{model:'m0',provider:'p0'}]),providers:Object.freeze(['p0']),surfaces:Object.freeze(['cli']),tasks:Object.freeze(['main'])}
 const state={...T.analyticsInitialState(),filters:{model:'missing-model',provider:'missing-provider',surface:'missing-surface',task:'missing-task'}}
 assert.doesNotThrow(()=>render(T.AnalyticsDashboard({data:{...fixture,options},state,dispatch:()=>{}})))
 assert.deepEqual(options.providers,['p0'])
})

test('baseline query is lazy and separate, rapid actions preserve every exact filter', async () => {
 T.$analytics.set({})
 globalThis.analyticsQueries=[]
 let tree=page()
 assert.equal(globalThis.analyticsQueries.length,1)
 const scope=T.analyticsScope('default','connected')
 const surface=nodes(tree,n=>n.type==='select'&&n.props['aria-label']==='Surface filter')[0]
 const task=nodes(tree,n=>n.type==='select'&&n.props['aria-label']==='Task filter')[0]
 surface.props.onChange({target:{value:'telegram'}})
 task.props.onChange({target:{value:'aux'}})
 assert.equal(T.$analytics.get()[scope].filters.surface,'telegram')
 assert.equal(T.$analytics.get()[scope].filters.task,'aux')
 const details=nodes(tree,n=>n.type==='details'&&n.props.className==='wm-baseline')[0]
 details.props.onToggle({currentTarget:{open:true}})
 globalThis.analyticsQueries=[]
 tree=page()
 assert.equal(globalThis.analyticsQueries.length,2)
 assert.ok(globalThis.analyticsQueries[1].queryKey.includes('historical-baseline'))
 assert.equal(globalThis.analyticsQueries[1].queryKey.includes('telegram'),false)
 const baseline = globalThis.analyticsQueries[1]
 await baseline.queryFn().catch(() => {})
 assert.equal(T.readCaptureIdentity(baseline.queryKey), T.membershipIdentityNow())
 const ledgerKey = ['spendsense', 'ledger', T.membershipDataIdentity(T.membershipIdentityNow()), baseline.queryKey[4], 'hybrid']
 assert.equal(T.readCaptureIdentity(ledgerKey), '')
 assert.ok(text(tree).includes('NOT included in period'))
})

test('keyboard repeats use current selected timestamp and Other toggles do not capture stale state', () => {
 T.$analytics.set({})
 const scope=T.analyticsScope('default','connected')
 T.$analytics.set({[scope]:{...T.analyticsInitialState(),distributionMetric:'cost'}})
 const data={...fixture,trend:{granularity:'day',buckets:[...fixture.trend.buckets,{ts:'2026-10-04T00:00:00Z',...metric()}]}}
 const tree=page(data)
 const point=nodes(tree,n=>n.props?.['data-trend-point']===0)[0]
 point.props.onKeyDown({key:'ArrowRight',preventDefault(){}})
 point.props.onKeyDown({key:'ArrowRight',preventDefault(){}})
 assert.equal(T.$analytics.get()[scope].trendIndex,2)
 const other=button(tree,'Inspect Other models · $7.00')
 other.props.onClick();other.props.onClick()
 assert.equal(T.$analytics.get()[scope].otherOpen,false)
})

test('delegation panel separates direct, delegated and auxiliary usage and filters exactly', () => {
 T.$analytics.set({})
 const scope=T.analyticsScope('default','connected')
 const byScope=[
  {scope:'direct',calls:10,tokens:1000,list_usd:2,cache_hit_rate:.9,economics:{savings_usd:1}},
  {scope:'subagent',calls:20,tokens:3000,list_usd:6,cache_hit_rate:.7,economics:{savings_usd:2}},
  {scope:'auxiliary',calls:2,tokens:100,list_usd:.1,cache_hit_rate:null,economics:{savings_usd:null}}
 ]
 const data={...fixture,by_scope:byScope,attribution:{child_sessions:4,known_sessions:9,unattributed_calls:0,cycles:0,complete:true}}
 let tree=page(data)
 assert.ok(text(tree).includes('Delegated operations'))
 assert.ok(text(tree).includes('Parent (direct)'))
 assert.ok(text(tree).includes('Subagents'))
 assert.ok(text(tree).includes('4 child sessions known'))
 assert.ok(text(tree).includes('Cache: parent 90.0% · workers 70.0%'))
 button(tree,'Delegation scope Subagents').props.onClick()
 assert.equal(T.$analytics.get()[scope].filters.scope,'subagent')
 tree=page({...data,attribution:{...data.attribution,unattributed_calls:3}})
 assert.ok(text(tree).includes('could not be attributed'))
})

test('economics comparison explains unchanged output cost and period uses calendar window labels', () => {
 const tree=page()
 const info=nodes(tree,n=>n.type==='info-tip'&&n.props.id==='usage-econ-cache-benefit')[0]
 assert.ok(info?.props.text.includes('output cost stays the same'),
  'the default panel stays clean and keeps the calculation detail in its info control')
 const select=nodes(tree,n=>n.type==='select'&&n.props['aria-label']==='Period filter')[0]
 assert.ok(text(select).includes('Today'))
 assert.ok(!text(select).includes('24 hours'))
})

test('gateway local calendar labels do not slice the UTC date under a BST label', () => {
 T.$analytics.set({})
 const data={...fixture,window:{...fixture.window,timezone:'BST',since:'2026-07-08T23:00:00+00:00',until:'2026-07-09T11:00:00+00:00',since_local:'2026-07-09T00:00:00+01:00',until_local:'2026-07-09T12:00:00+01:00'},trend:{granularity:'hour',buckets:[{...metric(),ts:'2026-07-08T23:00:00+00:00',ts_local:'2026-07-09T00:00:00+01:00'}]}}
 const tree=page(data)
 assert.ok(text(tree).includes('2026-07-09 → 2026-07-09 · BST'))
 const chart=nodes(tree,n=>n.props?.['data-chart']==='trend')[0]
 assert.ok(text(chart).includes('00:00 +01:00'))
 assert.ok(!text(chart).includes('23:00 UTC'))
 const point=nodes(tree,n=>n.props?.['data-trend-point']===0)[0]
 point.props.onKeyDown({key:'Enter',preventDefault(){}})
 assert.ok(text(page(data)).includes('2026-07-09 00:00:00+01:00'))
})

test('analytics scope renders without async inventory and isolates profile, socket and connection', () => {
 const host=globalThis.analyticsHost
 globalThis.analyticsRouteCalls=[]
 T.$analytics.set({})
 const scopes=[], analyticsKeys=[], baselineKeys=[]
 const cases=[['default','connected','local',10],['other','connected','local',10],['default','disconnected','local',10],['default','connected','remote',10],['default','connected','local',11]]
 try {
  for(const [index,[profile,gateway,connection,epoch]] of cases.entries()) {
   host.state.profile.set(profile)
   host.state.gateway.set(gateway)
   host.state.connectionId.set(connection)
   globalThis.analyticsEpoch=epoch
   let scope
   assert.doesNotThrow(()=>{scope=T.analyticsScope(profile,gateway)},'scope must not synchronously consume async profileRoutes')
   assert.equal(typeof scope,'string')
   assert.equal(T.analyticsScope(profile,gateway,connection),scope,'default connection matches the active synchronous atom')
   assert.equal(T.analyticsScope(profile,gateway),scope,'unchanged active route has stable identity')
   scopes.push(scope)
   globalThis.analyticsQueries=[]
   globalThis.analyticsSubscriptions=[]
   let tree
   assert.doesNotThrow(()=>{tree=page()},'real analytics page renders against the async SDK contract')
   assert.ok(globalThis.analyticsSubscriptions.includes(host.state.connectionId),'page subscribes to same-profile connection switches')
   const surface=nodes(tree,n=>n.type==='select' && n.props['aria-label']==='Surface filter')[0]
   const seenScope = scopes.slice(0, index).includes(scope)
   assert.equal(surface.props.value, seenScope ? 'surface-0' : '',
     seenScope ? 'the same scope keeps its filter across activation' : 'a new scope must not inherit another scope’s filter')
   analyticsKeys.push(JSON.stringify(globalThis.analyticsQueries[0].queryKey))
   surface.props.onChange({target:{value:`surface-${index}`}})
   const baseline=nodes(tree,n=>n.type==='details' && n.props.className==='wm-baseline')[0]
   assert.equal(baseline.props.open, seenScope, seenScope
     ? 'the same scope keeps its baseline disclosure across activation'
     : 'baseline visibility is scope-local too')
   baseline.props.onToggle({currentTarget:{open:true}})
   globalThis.analyticsQueries=[]
   page()
   assert.equal(globalThis.analyticsQueries.length,2)
   const [analyticsQuery,baselineQuery]=globalThis.analyticsQueries
   assert.ok(analyticsQuery.queryKey.includes(scope))
   assert.ok(analyticsQuery.queryKey.includes(`surface-${index}`))
   assert.ok(baselineQuery.queryKey.includes(scope))
   baselineKeys.push(JSON.stringify(baselineQuery.queryKey))
   assert.equal(T.$analytics.get()[scope].filters.surface,`surface-${index}`)
  }
  assert.equal(scopes[4],scopes[0],'a new activation of the same profile, socket and connection keeps the scope')
  assert.equal(new Set(scopes).size,4,'profile, socket and connection each isolate scope; activation does not')
  assert.equal(baselineKeys[4],baselineKeys[0],'the activation does not fork the baseline cache')
  assert.equal(new Set(analyticsKeys.slice(0,4)).size,4,'analytics query caches are isolated by profile, socket and connection')
  assert.equal(new Set(baselineKeys.slice(0,4)).size,4,'baseline query caches are isolated by profile, socket and connection')
  assert.equal(Object.keys(T.$analytics.get()).length,4,'state is keyed by those scopes')
  assert.equal(T.$analytics.get()[scopes[0]].filters.surface,'surface-4','the same scope keeps the latest filter, including across activation')
  assert.equal(T.$analytics.get()[scopes[1]].filters.surface,'surface-1','another profile keeps its own filter')
  assert.deepEqual(globalThis.analyticsRouteCalls,[],'neither scope calculation nor rendering performs route-inventory I/O')
 } finally {
  host.state.profile.set('default')
  host.state.gateway.set('connected')
  host.state.connectionId.set('local')
  delete globalThis.analyticsEpoch
  delete globalThis.analyticsSubscriptions
  T.$analytics.set({})
 }
})
test('provider follows the active selection instead of a cached session route', async () => {
 assert.equal(typeof T.liveProvider,'function','provider resolver is exported')
 const openai = {model:'gpt-6.1-sol',provider:'openai-codex'}
 const deepseek = {model:'deepseek/deepseek-v4.1-flash',provider:'commandcode'}
 assert.equal(T.liveProvider(openai,'gpt-6.1-sol'),'openai-codex')
 assert.equal(T.liveProvider(openai,'deepseek/deepseek-v4.1-flash'),'','a switched-away provider must not be shown')
 assert.equal(T.liveProvider(deepseek,'deepseek-v4.1-flash'),'commandcode','bare id matches a namespaced payload')
 assert.equal(T.liveProvider({provider:'commandcode'},'anything'),'commandcode','no payload model means no contradiction')
 const a=T.catalogQuery('sess','gpt-6.1-sol',true), b=T.catalogQuery('sess','deepseek/deepseek-v4.1-flash',true)
 assert.notDeepEqual(a.queryKey,b.queryKey,'a model switch must miss the cache')
 assert.equal(a.staleTime,0,'a live session payload is never served stale')
 assert.notEqual(T.catalogQuery(null).staleTime,0,'the global picker catalog may stay warm')
})

test('usage capture prices with a recent catalogue for the switched model', async () => {
 T.$ledger.set(T.emptyLedger())
 T.$automaticModelOptions.set(true)
 const model = 'deepseek/deepseek-v4.1-flash'
 const query = T.catalogQuery('session-1', model, true)
 globalThis.analyticsCatalogueCache.set(JSON.stringify(query.queryKey), {
   data: { model, provider: 'commandcode', providers: [] }, dataUpdatedAt: Date.now()
 })
 try {
   await T.enqueueUsage('session-1', { model, input: 1000, output: 10, calls: 1 })
   const row = T.summarize(T.$ledger.get(), () => true, null).rows.find(r => r.model === model)
   assert.equal(row.provider, 'commandcode')
 } finally {
   globalThis.analyticsCatalogueCache.clear()
   T.$automaticModelOptions.set(false)
 }
})

test('analytics rejects stale or reactivated gateway requests', async () => {
 const h = globalThis.analyticsHost
 const scope = T.analyticsScope(h.state.profile.get(),h.state.gateway.get(),h.state.connectionId.get())
 let resolve
 T.setRest(() => new Promise(r => { resolve = r }))
 const pending = T.analyticsQuery(7,{},scope).queryFn()
 h.state.connectionId.set('other')
 resolve({ok:true})
 await assert.rejects(pending,/connection changed/i)
 await assert.rejects(T.analyticsQuery(7,{},scope).queryFn(),/connection changed/i)
 h.state.connectionId.set('local')
 const reactivation = T.analyticsQuery(7,{},scope)
 globalThis.analyticsEpoch = (globalThis.analyticsEpoch ?? 0) + 1
 await assert.rejects(reactivation.queryFn(),/connection changed/i)
 T.setRest(async () => ({ ok: true, totals: { calls: 1 } }))
 const fresh = await T.analyticsQuery(7,{},scope).queryFn()
 assert.equal(fresh.totals.calls, 1, 'a read started after the new activation is accepted')
})

test('usage queued on a previous activation cannot settle on the new gateway', async () => {
 T.$ledger.set(T.emptyLedger())
 const h = globalThis.analyticsHost
 const pending = T.enqueueUsage('synthetic-session', { model: 'model', input: 100, output: 10, calls: 1 })
 h.state.connectionId.set('other')
 try {
   await pending
   assert.deepEqual(T.$ledger.get(), T.emptyLedger())
 } finally {
   h.state.connectionId.set('local')
 }
})

test('a stalled catalogue never queues usage or starts repeated intake requests', async () => {
 T.$ledger.set(T.emptyLedger())
 T.$automaticModelOptions.set(true)
 let resolve
 const requests = []
 globalThis.__catalog = (method, params, timeout) => {
   requests.push({ method, params, timeout })
   return new Promise(r => { resolve = r })
 }
 try {
   const tick = (input, calls) => T.enqueueUsage('stalled-session', { model: 'model', input, output: 10, calls })
   await tick(100, 1)
   await tick(100, 1)
   await tick(250, 2)
   const row = T.summarize(T.$ledger.get(), () => true, null).rows[0]
   assert.equal(row.input, 250)
   assert.equal(row.calls, 2)
   assert.equal(row.provider, '')
   assert.deepEqual(requests, [{ method: 'model.options', params: { session_id: 'stalled-session' }, timeout: 5000 }])
 } finally {
   resolve?.({ model: 'model', provider: 'test', providers: [] })
   await new Promise(r => setImmediate(r))
   globalThis.analyticsCatalogueCache.clear()
   delete globalThis.__catalog
   T.$automaticModelOptions.set(false)
 }
})

test('a backend price cannot cross gateway activations', async () => {
 const h = globalThis.analyticsHost
 let resolve
 T.setRest(() => new Promise(r => { resolve = r }))
 const pending = T.ensureBackendRate('synthetic-provider', 'synthetic-model')
 h.state.connectionId.set('different')
 resolve({rate:{input:1, output:2, cache_read:0.5}})
 await pending
 assert.notEqual(T.resolveRates({provider:'synthetic-provider', model:'synthetic-model'}).origin, 'backend')
 h.state.connectionId.set('local')
 assert.notEqual(T.resolveRates({provider:'synthetic-provider', model:'synthetic-model'}).origin, 'backend')
})

test('editing a rule preserves nested rates and unrelated model allowances', () => {
 const original = { id:'route', provider:'example', kind:'custom', label:'old', currency:'USD',
   rate_override:{input:1,output:2,cache_read:0.1,cache_write:0.3},
   allowances:{'model-a':8,'model-b':12}, allowance_usd:30, billing_cycle:{day:7,timezone:'UTC'} }
 const draft = T.profileDraft(original,'scope')
 const result = T.profilePayload({...draft,label:'new'})
 assert.deepEqual(result.rate_override,original.rate_override)
 assert.deepEqual(result.allowances,original.allowances)
 assert.equal(result.allowance_usd,30)
 assert.deepEqual(result.billing_cycle,original.billing_cycle)
 assert.equal(result.currency,'USD')
})

test('saving without a billing day keeps a stored day-less cycle', () => {
 const original = { id:'route', provider:'example', kind:'custom', billing_cycle:{timezone:'UTC'} }
 const draft = T.profileDraft(original,'scope')
 assert.equal(draft.cycle_day, '')
 assert.deepEqual(T.profileDraftErrors(draft), [])
 const result = T.profilePayload(draft)
 assert.deepEqual(result.billing_cycle, {timezone:'UTC'})
 const bare = T.profilePayload(T.profileDraft({id:'route',provider:'example',kind:'custom'},'scope'))
 assert.equal(bare.billing_cycle, undefined)
})

test('clearing a model allowance removes that entry and keeps unrelated allowances', () => {
 const original={id:'route',provider:'example',kind:'prepaid',allowances:{'model-a':8,'model-b':12}}
 const draft=T.profileDraft(original,'scope')
 const result=T.profilePayload({...draft,allowance_usd:''})
 assert.deepEqual(result.allowances,{'model-b':12})
})

test('explorer unit costs stay unknown while any tokens are unpriced', () => {
 assert.equal(typeof T.explorerUnitCosts,'function','unit-cost helper is exported')
 assert.deepEqual(T.explorerUnitCosts({calls:10,tokens:100,list_usd:1,unpriced_tokens:90}),{per_call:null,per_million:null},
   'a partial subtotal divided by all calls would understate the rate')
 assert.deepEqual(T.explorerUnitCosts({calls:10,tokens:100,list_usd:1,unpriced_tokens:0}),{per_call:0.1,per_million:10000})
 assert.deepEqual(T.explorerUnitCosts({calls:10,tokens:100,list_usd:1}),{per_call:0.1,per_million:10000})
 assert.deepEqual(T.explorerUnitCosts({calls:10,tokens:100,list_usd:null,unpriced_tokens:0}),{per_call:null,per_million:null})
})

test('unpriced zero-token calls withhold per-call cost and mark the API subtotal partial', () => {
 const row = {model:'m',provider:'p',calls:10,tokens:100,list_usd:1,
  priced_tokens:100,unpriced_tokens:0,unpriced_calls:1}
 assert.deepEqual(T.explorerUnitCosts(row),{per_call:null,per_million:10000},
  'per-call cost cannot divide a known subtotal by calls whose value is incomplete')
 const tree = render(T.AnalyticsExplorer({data:{by_model:[row]},
  state:{...T.analyticsInitialState(),showAllModels:true,columnMode:'all'},dispatch:()=>{}}))
 const apiCell = nodes(tree,n=>n.type==='span' && n.props?.className==='wm-warn'
  && text(n).includes('$1.00'))[0]
 assert.ok(apiCell,'the known API-equivalent subtotal is visibly partial when a call is unpriced')
 assert.ok(text(apiCell).includes('partial'))
 const cells = nodes(tree,n=>n.type==='td')
 const rowCells = cells.slice(0,T.ANALYTICS_COLUMNS.length)
 const perCallIndex = T.ANALYTICS_COLUMNS.findIndex(([key])=>key==='per_call')
 const perMillionIndex = T.ANALYTICS_COLUMNS.findIndex(([key])=>key==='per_million')
 const pricingIndex = T.ANALYTICS_COLUMNS.findIndex(([key])=>key==='pricing')
 assert.equal(text(rowCells[perCallIndex]),'—')
 assert.equal(text(rowCells[perMillionIndex]),'$10000.00')
 assert.match(text(rowCells[pricingIndex]),/Price evidence incomplete · 1 call\./)
})

test('explorer CSV keeps price coverage beside the unit costs', () => {
 const csv=T.analyticsExplorerCsv([{model:'m',provider:'p',calls:10,tokens:100,list_usd:1,per_call:null,per_million:null,
   priced_tokens:10,unpriced_tokens:90,cache_hit_rate:.5,provider_effective_usd:null,api_expenditure_usd:null}])
 const [head,line]=csv.trim().split('\n')
 assert.ok(head.includes('priced_tokens') && head.includes('unpriced_tokens'),head)
 // The trailing effective_usd and expenditure_usd columns are empty here.
 assert.deepEqual(line.split(',').slice(-4,-2),['10','90'])
 assert.deepEqual(line.split(',').slice(-2),['',''])
})

test('explorer CSV appends the effective and expenditure columns', () => {
 const csv=T.analyticsExplorerCsv([{model:'m',provider:'nous',calls:10,tokens:100,list_usd:1,per_call:null,per_million:null,
   priced_tokens:100,unpriced_tokens:0,cache_hit_rate:.5,provider_effective_usd:0.038529,
   api_expenditure_usd:0.038529,api_expenditure_basis:'exact'}])
 const [head,line]=csv.trim().split('\n')
 assert.ok(head.endsWith('expenditure_usd'),head)
 assert.deepEqual(line.split(',').slice(-2),['0.038529','0.038529'])
 // A partial subtotal exports empty, never an unqualified figure.
 const partial=T.analyticsExplorerCsv([{model:'m',provider:'nous',calls:10,tokens:100,list_usd:1,per_call:null,per_million:null,
   priced_tokens:100,unpriced_tokens:0,cache_hit_rate:.5,provider_effective_usd:null,
   api_expenditure_usd:0.02,api_expenditure_basis:'partial'}])
 assert.equal(partial.trim().split('\n')[1].split(',').slice(-1)[0],'')
})

// --- PR28: analytics note_codes ------------------------------------------------
const noteEn = (key, ...args) => {
 const entry = T.I18N.en[key]
 return typeof entry === 'function' ? entry(...args) : entry ?? key
}
const noteZh = (key, ...args) => {
 const entry = T.I18N.zh[key]
 return typeof entry === 'function' ? entry(...args) : entry ?? key
}

test('every emitted analytics economics gap reason has a readable English and Chinese label', () => {
 const reasons = ['call_failed','usage_missing','provider_unidentified','model_unidentified',
  'cache_provenance_unknown','provider_price_catalogue_missing','price_evidence_missing',
  'rate_unavailable','tier_rate_unavailable','missing_base_rate',
  'missing_cache_read_rate','missing_cache_write_rate']
 for (const reason of reasons) {
  const key = T.OV_GAP_REASON_KEYS[reason]
  assert.ok(key, `mapped reason ${reason}`)
  assert.notEqual(noteEn(key), key, `English translates ${key}`)
  assert.notEqual(noteZh(key), key, `Chinese translates ${key}`)
  assert.notEqual(T.analyticsGapReasonLabel(reason, noteEn), key)
  assert.notEqual(T.analyticsGapReasonLabel(reason, noteZh), key)
  assert.notEqual(T.analyticsGapReasonLabel(reason, noteEn), reason)
  assert.notEqual(T.analyticsGapReasonLabel(reason, noteZh), reason)
 }
})

test('analytics pricing keeps token coverage separate from calls lacking evidence in both locales', () => {
 for (const language of ['en','zh']) {
  const t = (key, ...args) => {
   const entry = T.I18N[language][key]
   return typeof entry === 'function' ? entry(...args) : entry ?? key
  }
  const allTokensPriced = T.analyticsPricing({tokens:100,calls:10,priced_tokens:100,
   unpriced_tokens:0,unpriced_calls:1,list_usd:1},t)
  assert.match(allTokensPriced,/1/)
  assert.match(allTokensPriced,/evidence|证据/)
  const mixed = T.analyticsPricing({tokens:100,calls:10,priced_tokens:90,
   unpriced_tokens:10,unpriced_calls:1,list_usd:0.9},t)
  assert.match(mixed,/90\.0%/)
  assert.match(mixed,/1/)
  const overview = T.I18N[language].ovUnpriced
  assert.equal(typeof overview, 'string', 'Overview uses one concise pricing-coverage summary')
  assert.match(overview, language === 'en' ? /backend usage in the last 30 days/ : /过去 30 天.*后端用量/)
  assert.match(overview, language === 'en' ? /pricing evidence is incomplete/i : /缺少完整定价证据/)
  assert.doesNotMatch(overview, language === 'en' ? /0 tokens|1 call\(s\)/ : /0 个 token|1 次调用/)
 }
})

test('analytics notes render backend-identical English from codes', () => {
 const notes = [
  'Only timestamped calls in [since, until) are counted; no historical usage is inferred. Buckets follow local calendar boundaries and carry explicit UTC timestamps, including across DST.',
  'Calls with provider errors or missing usage keep their tokens but are unpriced.',
  'Economics excluded 4 calls: missing price.',
 ]
 const codes = [
  { code: 'ov_note_window', params: {} },
  { code: 'ov_note_errors', params: {} },
  { code: 'ov_note_gap', params: { count: 4, reason: 'missing price' } },
 ]
 assert.deepEqual(T.analyticsNotesText(notes, codes, noteEn), notes)
})

test('analytics notes translate to Chinese and fall back per entry', () => {
 const notes = ['Calls with provider errors or missing usage keep their tokens but are unpriced.', 'custom note kept']
 const codes = [{ code: 'ov_note_errors', params: {} }, { code: 'ov_note_future', params: {} }]
 const out = T.analyticsNotesText(notes, codes, noteZh)
 assert.ok(out[0].includes('调用') && !out[0].includes('unpriced'))
 assert.equal(out[1], 'custom note kept')
 // Missing or short code lists pass the English notes through untouched.
 assert.deepEqual(T.analyticsNotesText(notes, null, noteZh), notes)
 assert.deepEqual(T.analyticsNotesText(notes, [], noteEn), notes)
 // A gap entry without params falls back rather than printing undefined.
 assert.equal(T.analyticsNoteText({ code: 'ov_note_gap', params: {} }, notes[1], noteEn), notes[1])
})

test('known gap reasons translate in both languages and unknown ids pass through', () => {
 const entry = reason => ({ code: 'ov_note_gap', params: { count: 4, reason } })
 assert.equal(T.analyticsNoteText(entry('cache_provenance_unknown'), 'x', noteEn),
  'Economics excluded 4 calls: Cache source cannot be determined.')
 assert.equal(T.analyticsNoteText(entry('cache_provenance_unknown'), 'x', noteZh),
  'Economics 已排除 4 次调用：无法确定缓存来源。')
 assert.equal(T.analyticsGapReasonLabel('missing_cache_write_rate', noteZh), '缺少缓存写入费率')
 // Unknown future reasons pass through raw in both locales.
 assert.equal(T.analyticsGapReasonLabel('future_reason', noteZh), 'future_reason')
 assert.equal(T.analyticsNoteText(entry('future_reason'), 'x', noteEn),
  'Economics excluded 4 calls: future_reason.')
})

test('the Usage KPI reports the API-equivalent value, never a membership-zero expenditure', () => {
 // Owner terminology: API Expenditure names actual spend and lives on the
 // Overview; Usage reports API-equivalent value — true expenditure plus the
 // value of usage a membership covered. A session on a paid membership must
 // still show what its tokens were worth, not $0.00.
 T.$analytics.set({})
 globalThis.analyticsLanguage='en'
 const data={...fixture,totals:{...fixture.totals,list_usd:12.5,unpriced_tokens:0,unpriced_calls:0,
  api_expenditure_usd:0,api_expenditure_basis:'exact',
  economics:{...fixture.totals.economics,api_equivalent_basis:'exact'}}}
 const usage=page(data)
 const usageAmount=nodes(usage,node=>node.type==='div'&&String(node.props.className||'').split(/\s+/).includes('wm-kpi-figure'))[0]
 assert.equal(text(usageAmount),'$12.50','the equivalent value renders, not the zero expenditure')
 const summary=nodes(usage,n=>n.type==='div'&&String(n.props.className||'').split(/\s+/).includes('wm-usage-summary'))[0]
 assert.match(text(summary),/API-equivalent/)
 assert.doesNotMatch(text(summary),/API expenditure/)
})

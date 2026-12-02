import React from 'react'
import {createRoot} from 'react-dom/client'
import plugin, {__test as T} from '../desktop/plugin.js'
import {usageHealth} from './usage-fixtures.mjs'
import {QueryClientProvider, queryClient, $testConnectionId, $testProfile, i18nBackend} from '@hermes/plugin-sdk'
const p=new URLSearchParams(location.search), locale=p.get('locale')==='zh'?'zh':'en'
document.body.dataset.theme=p.get('theme')||'dark'
i18nBackend.t=(key,...args)=>{const v=T.I18N[locale][key];return typeof v==='function'?v(...args):v??key}
const base={calls:12,tokens:42000,list_usd:1.2,api_expenditure_usd:.4,api_expenditure_basis:'exact', cache_read_tokens:2000,cache_write_tokens:300,cache_read_state:'reported',cache_write_state:'reported',economics:{api_equivalent_basis:'exact'}}
const payload={ok:true,totals:base,projects:[{...base,id:'a'.repeat(64),path:'/synthetic/one/Project Alpha',kind:'repository'},{...base,id:'b'.repeat(64),path:'/synthetic/two/Project Alpha',kind:'directory'}],project_months:[{...base,id:'a'.repeat(64),month:'2026-12'}],by_model:[{...base,model:'example-model',provider:'example'}],trend:{granularity:'day',buckets:Array.from({length:7},(_,i)=>({...base,ts:`2026-11-${String(20+i).padStart(2,'0')}T00:00:00Z`,input_tokens:5000+i*1000,output_tokens:1000+i*100,cache_read_tokens:2000,cache_write_tokens:300}))},window:{timezone:'UTC'}}
plugin.register({rest:async path=>String(path).startsWith('/projects?')?payload:String(path)==='/health'?usageHealth(T.REQUIRED_BACKEND_CONTRACT):{ok:true},storage:{get:(_k,f)=>f,set(){},delete(){}},register(){},registerMany(){},onDispose(){},onEvent:()=>()=>{},setTimeout:fn=>{const id=setTimeout(fn,0);return()=>clearTimeout(id)},setInterval:()=>()=>{},addEventListener:()=>()=>{},os:{},i18n:{register(){},t:k=>k}})
const reports=p.get('surface')==='reports'
$testConnectionId.set('gateway-a');$testProfile.set('default');T.$ledgerTab.set(reports?'reports':'projects')
createRoot(document.getElementById('root')).render(React.createElement(QueryClientProvider,{client:queryClient},React.createElement(reports?T.ReportsRoot:T.ProjectsPage)))

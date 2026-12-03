import assert from 'node:assert/strict'
import {createServer} from 'node:http'
import {mkdtempSync,readFileSync,rmSync,writeFileSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {fileURLToPath,pathToFileURL} from 'node:url'
import {test} from 'node:test'
import {findChromiumBinary,launchChromium,connectToChromium,stopChromium,withIsolatedPage,pollForValue} from './chromium-lifecycle.mjs'
const root=fileURLToPath(new URL('..',import.meta.url)), chrome=findChromiumBinary()
test('Projects layout is responsive and keyboard reachable', {skip:!chrome}, async()=>{
 const work=mkdtempSync(join(tmpdir(),'wm-project-layout-'));let browser,server,connection
 try {
  const esbuild=(await import(pathToFileURL(join(root,'test/harness/node_modules/esbuild/lib/main.js')).href)).default
  const bundle=join(work,'page.js');await esbuild.build({entryPoints:[join(root,'test/projects-layout.page.jsx')],bundle:true,format:'iife',platform:'browser',outfile:bundle,jsx:'automatic',alias:{'@hermes/plugin-sdk':join(root,'test/reports-layout.sdk.mjs'),react:join(root,'test/harness/node_modules/react'),'react-dom':join(root,'test/harness/node_modules/react-dom')},logLevel:'warning'})
  const html=`<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><style>*{box-sizing:border-box}html,body{margin:0}body{font:13px system-ui;--ui-fill-primary:#fff;--ui-fill-secondary:#eee;--ui-text-primary:#151823;--ui-text-secondary:#414655;--ui-text-tertiary:#555;--ui-text-quaternary:#666;--ui-stroke-secondary:#bbb;--ui-accent:#3157c0;--ui-success:#087f5b}body[data-theme=dark]{background:#12141a;--ui-fill-primary:#12141a;--ui-fill-secondary:#1a1d26;--ui-text-primary:#eef0f6;--ui-text-secondary:#b9bdd1;--ui-text-tertiary:#a9aec6;--ui-text-quaternary:#9398b0;--ui-stroke-secondary:#2b2f40;--ui-accent:#7fa0ff;--ui-success:#2dd4bf}</style><div id="root"></div><script>${readFileSync(bundle,'utf8')}</script>`
  server=createServer((_req,res)=>{res.setHeader('content-type','text/html');res.end(html)});await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve))
  browser=await launchChromium({binary:chrome,profileDir:join(work,'profile')});connection=await connectToChromium(browser.port)
  for(const locale of ['en','zh']) for(const width of [380,1200]) {
   const theme=locale==='en'?'dark':'light'
   await withIsolatedPage(connection.client,{url:`http://127.0.0.1:${server.address().port}/?locale=${locale}&theme=${theme}`,width,height:1000,run:async page=>{
    const result=await pollForValue(t=>page.evaluate(`(()=>{const cards=document.querySelectorAll('.wm-usage-summary .wm-kpi');if(cards.length!==4)return null;return JSON.stringify({width:document.documentElement.clientWidth,scroll:document.documentElement.scrollWidth,cards:cards.length,picker:!!document.querySelector('input[type=checkbox]'),heading:document.querySelector('h1')?.textContent})})()`,t),{label:'Projects layout'})
    const value=typeof result==='string'?JSON.parse(result):result
    assert.equal(value.cards,4);assert.equal(value.picker,true);assert.ok(value.scroll<=value.width+1)
    const hiddenPaths=await page.evaluate("document.querySelector('main').textContent.includes('/synthetic/')")
    assert.equal(hiddenPaths.result.value,false,'project paths are not shown by default')
    await page.evaluate("document.querySelector('.wm-project-option .wm-info-btn').focus()")
    await pollForValue(ms=>page.evaluate("document.querySelector('[role=tooltip]') ? 'true' : null",ms),{label:'Project selector details'})
    const tip=await page.evaluate("(()=>{const e=document.querySelector('[role=tooltip]');const r=e.getBoundingClientRect();return {text:e.textContent,left:r.left,right:r.right}})()")
    assert.match(tip.result.value.text,/\/synthetic\/one\/Project Alpha/)
    assert.ok(tip.result.value.left>=-1 && tip.result.value.right<=width+1,'project details remain in the viewport')
    await page.command('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape',windowsVirtualKeyCode:27})
    await page.command('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape',windowsVirtualKeyCode:27})
    const closed=await page.evaluate("document.querySelector('[role=tooltip]')===null")
    assert.equal(closed.result.value,true,'Escape closes the project details')
    await page.evaluate("(()=>{const e=document.querySelector('.wm-project-table .wm-info-btn');e.scrollIntoView({block:'center'});e.focus()})()")
    await pollForValue(ms=>page.evaluate("(()=>{const e=document.querySelector('[role=tooltip]');return e && getComputedStyle(e).visibility==='visible' ? 'true' : null})()",ms),{label:'Project table details'})
    const visible=await page.evaluate("(()=>{const e=document.querySelector('[role=tooltip]');const r=e.getBoundingClientRect();const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);return {text:e.textContent,visible:!!hit && (hit===e || e.contains(hit)),left:r.left,right:r.right}})()")
    assert.match(visible.result.value.text,/\/synthetic\/one\/Project Alpha/)
    assert.equal(visible.result.value.visible,true,'table details escape the scrolling region')
    assert.ok(visible.result.value.left>=-1 && visible.result.value.right<=width+1)
    await page.command('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape',windowsVirtualKeyCode:27})
    await page.command('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape',windowsVirtualKeyCode:27})
    await page.evaluate("document.querySelector('input[type=checkbox]').focus()")
    await page.command('Input.dispatchKeyEvent',{type:'keyDown',key:' ',code:'Space',windowsVirtualKeyCode:32})
    await page.command('Input.dispatchKeyEvent',{type:'keyUp',key:' ',code:'Space',windowsVirtualKeyCode:32})
    const checked=await page.evaluate("document.querySelector('input[type=checkbox]').checked")
    assert.equal(checked.result.value,true,'Space selects the focused project')
    if(process.env.WP58_SCREENSHOT_DIR){const shot=await page.command('Page.captureScreenshot',{format:'png',captureBeyondViewport:true});writeFileSync(join(process.env.WP58_SCREENSHOT_DIR,`projects-${locale}-${theme}-${width}.png`),Buffer.from(shot.data,'base64'))}
   }})
  }
  for(const locale of ['en','zh']) for(const width of [380,1200]) {
   const theme=locale==='en'?'dark':'light'
   await withIsolatedPage(connection.client,{url:`http://127.0.0.1:${server.address().port}/?locale=${locale}&theme=${theme}&surface=reports`,width,height:1000,run:async page=>{
    const open=locale==='zh'?'项目报告':'Project report', generate=locale==='zh'?'生成报告':'Generate report'
    await pollForValue(ms=>page.evaluate(`(()=>{const e=[...document.querySelectorAll('button')].find(b=>b.textContent===${JSON.stringify(open)});if(!e)return null;e.click();return 'true'})()`,ms),{label:'Open project report'})
    await pollForValue(ms=>page.evaluate("document.querySelector('.wm-project-picker input') ? 'true' : null",ms),{label:'Project report options'})
    await page.evaluate(`([...document.querySelectorAll('button')].find(b=>b.textContent===${JSON.stringify(generate)})).click()`)
    await pollForValue(ms=>page.evaluate("document.querySelector('[data-section=projects] .wm-info-btn') ? 'true' : null",ms),{label:'Generated project report'})
    const hidden=await page.evaluate("document.querySelector('.wm-digest').textContent.includes('/synthetic/')")
    assert.equal(hidden.result.value,false,'report hides project paths by default')
    await page.evaluate("(()=>{const e=document.querySelector('[data-section=projects] .wm-info-btn');e.scrollIntoView({block:'center'});e.focus()})()")
    await pollForValue(ms=>page.evaluate("(()=>{const e=document.querySelector('[role=tooltip]');return e && getComputedStyle(e).visibility==='visible' ? 'true' : null})()",ms),{label:'Report project details'})
    const tip=await page.evaluate("(()=>{const e=document.querySelector('[role=tooltip]');const r=e.getBoundingClientRect();const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);return {text:e.textContent,visible:!!hit && (hit===e || e.contains(hit)),left:r.left,right:r.right}})()")
    assert.match(tip.result.value.text,/\/synthetic\/one\/Project Alpha/)
    assert.equal(tip.result.value.visible,true,'report details escape the scrolling region')
    assert.ok(tip.result.value.left>=-1 && tip.result.value.right<=width+1)
   }})
  }
 } finally {
  const errors=[]
  try { if(browser) await stopChromium({...browser,client:connection?.client}) } catch(error) { errors.push(error) }
  try { connection?.socket.close() } catch(error) { errors.push(error) }
  try { if(server) await new Promise((resolve,reject)=>server.close(error=>error?reject(error):resolve())) } catch(error) { errors.push(error) }
  try { rmSync(work,{recursive:true,force:true,maxRetries:5,retryDelay:100}) } catch(error) { errors.push(error) }
  if(errors.length) throw new AggregateError(errors,'Projects browser cleanup failed')
 }
})

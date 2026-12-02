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
    await page.evaluate("document.querySelector('input[type=checkbox]').focus()")
    await page.command('Input.dispatchKeyEvent',{type:'keyDown',key:' ',code:'Space',windowsVirtualKeyCode:32})
    await page.command('Input.dispatchKeyEvent',{type:'keyUp',key:' ',code:'Space',windowsVirtualKeyCode:32})
    const checked=await page.evaluate("document.querySelector('input[type=checkbox]').checked")
    assert.equal(checked.result.value,true,'Space selects the focused project')
    if(process.env.WP58_SCREENSHOT_DIR){const shot=await page.command('Page.captureScreenshot',{format:'png',captureBeyondViewport:true});writeFileSync(join(process.env.WP58_SCREENSHOT_DIR,`projects-${locale}-${theme}-${width}.png`),Buffer.from(shot.data,'base64'))}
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

const fs=require('fs'),assert=require('assert/strict');
const {chromium}=require('C:/Users/JG/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const root='D:/ai/deepseek/毕业设计',out=__dirname;
const read=p=>JSON.parse(fs.readFileSync(p,'utf8').replace(/^\uFEFF/,''));
const meta=read(root+'/docs/实施/证据/T4-本机运行状态.json'),report=read(root+'/docs/实施/证据/T4-真实连通.json');
const ev={realModelCallsAdded:0,pages:[],externalRequests:[],unexpectedPosts:[],pageErrors:[]};
(async()=>{let browser;try{
 const login=fs.readFileSync(meta.CredentialFile,'utf8');
 const username=login.match(/用户名：\s*([^\s]+)/)?.[1],password=login.match(/密码：\s*([^\s]+)/)?.[1];assert(username&&password,'演示登录格式异常');
 browser=await chromium.launch({channel:'msedge',headless:true});const ctx=await browser.newContext({viewport:{width:1440,height:1000}});
 await ctx.route('**/*',r=>{const q=r.request(),u=q.url();if(!u.startsWith(meta.URL)){ev.externalRequests.push(u);return r.abort();}if(q.method()==='POST'&&!new URL(u).pathname.startsWith('/admin/login/')){ev.unexpectedPosts.push(new URL(u).pathname);return r.abort();}return r.continue();});
 const page=await ctx.newPage();page.on('pageerror',e=>ev.pageErrors.push(e.message));
 await page.goto(meta.URL+'admin/');await page.locator('[name=username]').fill(username);await page.locator('[name=password]').fill(password);await page.locator('input[type=submit]').click();await page.waitForLoadState('networkidle');assert(!page.url().includes('/login/'));
 const trip=meta.URL+`planning/trips/${report.trip_id}/`;
 for(const stage of ['search','suggest']){
  const record=report.stages[stage];const response=await page.goto(trip+`ai/batches/${record.id}/`);assert.equal(response.status(),200);
  const text=await page.locator('main').innerText();assert(text.includes('live'));assert(text.includes('用量估算'));assert(text.includes('核算解释'));
  const cost=record.calls[0].settled_micros;assert(text.includes(String(cost)),'真实用量估算未显示');
  assert(text.includes(String(record.duration_ms)),'真实总耗时未显示');
  if(stage==='suggest')assert.equal(await page.getByRole('link',{name:/查看关联 GA 运行/}).count(),0);
  await page.screenshot({path:out+`/T4-live-${stage}-desktop.png`,fullPage:false});await page.setViewportSize({width:390,height:844});
  const size=await page.evaluate(()=>({width:innerWidth,scrollWidth:document.documentElement.scrollWidth}));assert.equal(size.width,size.scrollWidth);
  await page.screenshot({path:out+`/T4-live-${stage}-mobile.png`,fullPage:false});await page.setViewportSize({width:1440,height:1000});
  ev.pages.push({stage,batchId:record.id,status:response.status(),costMicros:cost,durationMs:record.duration_ms,size});
 }
 await page.goto(trip);assert(await page.getByRole('button',{name:'开始执行',exact:true}).isDisabled(),'验证自动采用/开始了行程');
 assert.equal(ev.externalRequests.length,0);assert.equal(ev.unexpectedPosts.length,0);assert.equal(ev.pageErrors.length,0);ev.passed=true;
}catch(e){ev.passed=false;ev.error=e.message;process.exitCode=1;}finally{if(browser)await browser.close();fs.writeFileSync(out+'/T4-live-browser-readonly.json',JSON.stringify(ev,null,2));console.log(JSON.stringify(ev));}})();

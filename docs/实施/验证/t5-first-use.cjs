// Independent first-use QA: isolated fixture DB, no real AI/map requests.
const {chromium}=require('C:/Users/JG/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const fs=require('fs'),crypto=require('crypto'),assert=require('assert/strict'),{spawn}=require('child_process');
const root='D:/ai/deepseek/毕业设计',out=__dirname,base='http://127.0.0.1:8735',id=Date.now();
const ev={startedUTC:new Date().toISOString(),steps:[],pageErrors:[],http500:[],externalBlocked:[],passed:false};
let server,browser,page,fd;
const pause=ms=>new Promise(r=>setTimeout(r,ms));
function record(name){ev.steps.push(name);console.log(name)}
async function submit(form){await form.locator('button[type=submit]').first().click();await page.waitForLoadState('networkidle')}
async function capture(name){
  await page.setViewportSize({width:1440,height:1000});
  await page.screenshot({path:out+`/T5-frontend-${name}-desktop.png`,fullPage:false});
  await page.setViewportSize({width:390,height:844});
  const widths=await page.evaluate(()=>({view:innerWidth,full:document.documentElement.scrollWidth}));
  assert.equal(widths.full,widths.view,name+' document overflow');
  await page.screenshot({path:out+`/T5-frontend-${name}-mobile.png`,fullPage:false});
  await page.setViewportSize({width:1440,height:1000});
}
async function openContaining(locator){
  await locator.evaluate(el=>{for(let p=el.parentElement;p;p=p.parentElement)if(p.tagName==='DETAILS')p.open=true});
}
(async()=>{try{
  try{const r=await fetch(base+'/');if(r.status)throw new Error('QA port already in use; refusing to use another instance')}catch(e){if(!String(e).includes('fetch failed'))throw e}
  fd=fs.openSync(out+'/T5-frontend-server.log','w');
  server=spawn(root+'/.venv/Scripts/python.exe',['-B','-X','utf8',out+'/t5-browser-server.py'],{cwd:root,windowsHide:true,env:{...process.env,T5_REVIEW_DB:`browser_review_t5_${id}.sqlite3`,T5_REVIEW_ADMIN_PASSWORD:crypto.randomBytes(20).toString('hex')},stdio:['ignore',fd,fd]});
  let ready=false;for(let i=0;i<120;i++){if(server.exitCode!==null)throw Error('QA server exited');try{if((await fetch(base+'/')).status===200){ready=true;break}}catch{}await pause(250)}
  assert(ready,'QA server not ready');
  browser=await chromium.launch({channel:'msedge',headless:true});
  const ctx=await browser.newContext({viewport:{width:1440,height:1000}});
  await ctx.route('**/*',r=>{if(r.request().url().startsWith(base+'/'))return r.continue();ev.externalBlocked.push(new URL(r.request().url()).hostname);return r.abort()});
  page=await ctx.newPage();page.on('pageerror',e=>ev.pageErrors.push(e.message));page.on('response',r=>{if(r.status()>=500)ev.http500.push({path:new URL(r.url()).pathname,status:r.status()})});
  await page.goto(base+'/');const homeText=await page.locator('main').innerText();
  assert(!/分享与评论[：:][^\n]*暂不能/.test(homeText),'stale share placeholder');
  assert(!/地图功能尚未开放/.test(homeText),'stale map placeholder');
  const guideLink=page.getByRole('link',{name:/如何试用|试用指南|使用指南/}).first();assert(await guideLink.count(),'no first-use guide link');
  ev.guidePath=await guideLink.getAttribute('href');await capture('home');await guideLink.click();await page.waitForLoadState('networkidle');
  assert((await page.locator('main').innerText()).includes('合成甲'),'guide missing concrete sample');record('访客能从首页找到完整合成示例指南');
  await page.goto(base+'/accounts/login/');await page.locator('[name=username]').fill('bob');await page.locator('[name=password]').fill('Passw0rd!2026');await submit(page.locator('form').filter({has:page.locator('[name=username]')}));
  await page.goto(base+'/planning/candidates/');
  for(const code of ['SYN-A','SYN-B']){
    const f=page.locator('form').filter({has:page.locator(`[name=place_code][value="${code}"]`)}).filter({has:page.locator('[name=action][value=add]')});
    await submit(f);
  }
  await submit(page.locator('form').filter({has:page.locator('[name=place_code][value="SYN-A"]')}).filter({has:page.locator('[name=action][value=toggle_must]')}));
  await capture('candidates');record('通过页面加入甲乙候选并将甲设为必去');
  await page.goto(base+'/planning/trips/');const create=page.locator('form').filter({has:page.locator('[name=trip_date]')});
  await create.locator('[name=name]').fill('独立首次试用');await create.locator('[name=trip_date]').fill('2026-11-07');await submit(create);
  const tripUrl=page.url();assert(/\/planning\/trips\/\d+\/$/.test(new URL(tripUrl).pathname),'create did not open workbench');
  const cf=page.locator('form[action$="/conditions/review/"]');await openContaining(cf);
  await cf.locator('[name=origin_code]').selectOption('SYN-O0');await cf.locator('[name=depart]').fill('09:00:00');await cf.locator('[name=deadline]').fill('18:00:00');await cf.locator('[name=budget_yuan]').fill('100.00');
  for(const x of await cf.locator('[name=rest_start],[name=rest_end]').all())await x.fill('');
  for(const x of await cf.locator('[name=interest_tags]').all())await x.uncheck();
  await cf.getByLabel('历史',{exact:true}).check();await cf.getByLabel('自然',{exact:true}).check();await submit(cf);
  const confirm=page.locator('form').filter({has:page.getByRole('button',{name:'确认并生成新条件版本',exact:true})});await submit(confirm);
  assert.equal(page.url(),tripUrl);assert(await page.getByRole('button',{name:'开始执行',exact:true}).isDisabled(),'must not start before adoption');
  await capture('workbench');record('新建行程并通过条件确认卡确认示例条件');
  const ga=page.locator('form[action$="/ga-search/"]');await openContaining(ga);await submit(ga);
  assert(/\/ga-runs\/\d+\/$/.test(new URL(page.url()).pathname),'GA did not reach result');
  const resultText=await page.locator('main').innerText();assert(resultText.includes('合成甲')&&resultText.includes('合成乙'),'GA sample omitted a candidate');
  await capture('result');record('默认参数纯GA生成包含甲乙的结果');
  await page.getByRole('link',{name:'进入比较与采用',exact:true}).click();await page.waitForLoadState('networkidle');await capture('compare');
  assert((await page.locator('main').innerText()).includes('30.00 元'),'comparison should display yuan');
  await page.getByRole('button',{name:'确认采用该预览',exact:true}).click();await page.waitForLoadState('networkidle');
  const start=page.getByRole('button',{name:'开始执行',exact:true});await openContaining(start);assert(await start.isEnabled(),'adopted plan not startable');record('比较后手动采用，开始执行由不可用变为可用');
  await start.click();await page.waitForLoadState('networkidle');
  if(!new URL(page.url()).pathname.startsWith('/execution/')){await page.getByRole('link',{name:'执行页',exact:true}).click();await page.waitForLoadState('networkidle')}
  assert(new URL(page.url()).pathname.startsWith('/execution/'),'no execution page');
  const report=page.locator('form[action$="/report/"]');await openContaining(report);await capture('execution');
  const newRecord=page.locator('main');assert((await newRecord.innerText()).includes('保存实际进度'),'execution report not available');record('采用后开始执行并进入实际进度页面');
  assert.equal(ev.pageErrors.length,0,'browser JS errors');assert.equal(ev.http500.length,0,'HTTP500');assert.equal(ev.externalBlocked.length,0,'unexpected external dependency');
  ev.passed=true;
}catch(e){ev.error=e.message;process.exitCode=1;console.error(e.stack)}finally{
  if(browser)await browser.close();if(server)server.kill();if(fd!==undefined)fs.closeSync(fd);
  ev.finishedUTC=new Date().toISOString();fs.writeFileSync(out+'/T5-frontend-independent.json',JSON.stringify(ev,null,2));
  console.log(JSON.stringify({passed:ev.passed,steps:ev.steps.length,error:ev.error}));
}})();

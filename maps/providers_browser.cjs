const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const [base, username, password] = process.argv.slice(2);
const output = process.env.TRAVEL_TEST_ARTIFACTS;
if (output) fs.mkdirSync(output, {recursive:true});
const amap = `window.__mapCreates=(window.__mapCreates||[]);window.AMap={
 Map:class{constructor(container){this.container=container;window.__lastMap='amap';window.__mapCreates.push('amap')}
 on(name,fn){if(name==='complete')setTimeout(fn,20)}setFitView(){}setCenter(p){window.__amapCenter=p}resize(){}destroy(){this.container.innerHTML=''}},
 Marker:class{constructor(o){this.o=o;this.el=o.content||document.createElement('span')}
 setMap(m){if(m)m.container.appendChild(this.el);else this.el.remove()}on(n,f){this.el.addEventListener(n,f)}getTitle(){return this.o.title}getPosition(){return this.o.position}setPosition(p){this.o.position=p}setzIndex(){}setLabel(){}},
 Polyline:class{constructor(o){window.__amapPath=o.path}setMap(){}on(){}}
};`;
function baidu(callback) { return `window.__mapCreates=(window.__mapCreates||[]);window.BMapGL={
 Point:class{constructor(lng,lat){this.lng=lng;this.lat=lat}},Overlay:class{},
 Map:class{constructor(container){this.container=container;window.__lastMap='baidu';window.__mapCreates.push('baidu')}
 centerAndZoom(p){window.__baiduCenter=p}enableScrollWheelZoom(){}addEventListener(n,f){if(n==='tilesloaded'&&!window.__failBaidu)setTimeout(f,20)}
 panTo(p){window.__baiduCenter=p}setViewport(p){window.__baiduViewport=p}checkResize(){}destroy(){this.container.innerHTML=''}
 getPanes(){return{labelPane:this.container}}pointToOverlayPixel(){return{x:170,y:140}}
 addOverlay(o){if(o.initialize)o._element=o.initialize(this);if(o.draw)o.draw()}removeOverlay(o){if(o._element)o._element.remove()}},
 Polyline:class{constructor(p){window.__baiduPath=p}addEventListener(){}}
};window[${JSON.stringify(callback)}]();`; }

(async()=>{
 const browser=await chromium.launch({channel:process.env.PLAYWRIGHT_CHANNEL||'msedge',headless:true});
 try {
  const context=await browser.newContext({viewport:{width:1440,height:1000}});
  let sdkCalls=0;
  const errors=[];
  const route=async route=>{
   const url=new URL(route.request().url());
   if(url.origin===base)return route.continue();
   if(url.hostname==='webapi.amap.com'){sdkCalls++;return route.fulfill({contentType:'application/javascript',body:amap})}
   if(url.hostname==='api.map.baidu.com'&&url.pathname==='/api'){sdkCalls++;return route.fulfill({contentType:'application/javascript',body:baidu(url.searchParams.get('callback'))})}
   return route.abort();
  };
  await context.route('**/*',route);
  await context.addInitScript(()=>{
   window.__clearedWatches=0;
   window.__watchRequests=0;
   navigator.geolocation.watchPosition=ok=>{window.__watchRequests++;setTimeout(()=>ok({coords:{longitude:112.98,latitude:28.19}}),20);return 42};
   navigator.geolocation.clearWatch=()=>window.__clearedWatches++;
  });
  const page=await context.newPage();
  page.on('pageerror',error=>errors.push(error.message));
  await page.goto(base+'/accounts/login/?next=/__map_fixture__/');
  await page.locator('[name=username]').fill(username);await page.locator('[name=password]').fill(password);
  await Promise.all([page.waitForNavigation(),page.getByRole('button',{name:'登录',exact:true}).click()]);
  const picker=page.locator('[data-map-provider]');
  const panel=page.locator('[data-map-panel]');
  const retry=page.locator('[data-map-retry]');
  const ready=()=>page.locator('[data-map-refresh]').waitFor({state:'visible'});
  await ready();
  assert.equal(await picker.inputValue(),'amap');
  assert.equal(await page.evaluate(()=>window._AMapSecurityConfig?.serviceHost),base+'/_AMapService');
  assert.equal(sdkCalls,1,'first screen loads without clicking');
  assert.equal(await page.evaluate(()=>window.__watchRequests),0);
  assert.equal(await retry.isVisible(),false);
  const beforeSwitch=sdkCalls;
  await picker.selectOption('baidu');
  await page.waitForFunction(()=>window.__lastMap==='baidu'&&!document.querySelector('[data-map-provider]').disabled);
  assert.equal(sdkCalls,beforeSwitch+1);
  await page.route('**/maps/preference/',r=>r.fulfill({status:500,body:'save failed'}));
  await picker.selectOption('amap');
  await page.locator('[data-map-preference-status]').filter({hasText:'保存失败'}).waitFor();
  assert.equal(await picker.inputValue(),'baidu');
  assert.equal(await page.evaluate(()=>window.__lastMap),'baidu');
  assert.equal(await panel.getAttribute('data-map-state'),'ready');
  await page.unroute('**/maps/preference/');
  await page.reload();
  await ready();
  assert.equal(await picker.inputValue(),'baidu');
  await page.locator('[data-map-target=P1]').click();
  assert.equal(await page.locator('.route-map-pin.is-selected').count(),1);
  assert.match(await page.locator('[data-map-navigation]').getAttribute('href'),/api.map.baidu.com/);
  const bd=await page.evaluate(()=>({center:window.__baiduCenter,path:window.__baiduPath}));
  assert.ok(bd.center.lng>112.99&&bd.center.lng<113.0,'GCJ point must be projected to BD09');
  assert.ok(bd.path[0].lng>112.986&&bd.path[0].lng<112.988,'road shape uses same projection');
  assert.equal(await page.evaluate(()=>window.__watchRequests),0);
  await page.locator('[data-map-location]').click();
  await page.waitForFunction(()=>document.querySelector('[data-map-location-status]').textContent.includes('位置已更新'));
  await picker.selectOption('amap');
  await page.waitForFunction(()=>window.__lastMap==='amap'&&!document.querySelector('[data-map-refresh]').hidden);
  assert.ok(await page.evaluate(()=>window.__clearedWatches>=1));
  assert.match(await page.locator('[data-map-navigation]').getAttribute('href'),/uri.amap.com/);
  assert.deepEqual(await page.evaluate(()=>window.__amapPath),[[112.98,28.19],[112.987,28.213]]);
  if(output)await page.screenshot({path:path.join(output,'map-1440.png')});
  await page.setViewportSize({width:390,height:844});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
  await page.clock.install();
  await page.evaluate(()=>window.__failBaidu=true);
  await picker.selectOption('baidu');await page.waitForFunction(()=>window.__lastMap==='baidu');
  const amapCount=await page.evaluate(()=>window.__mapCreates.filter(x=>x==='amap').length);
  await page.clock.fastForward(13000);
  await page.waitForFunction(()=>document.querySelector('[data-map-panel]').dataset.mapState==='failed');
  assert.equal(await picker.inputValue(),'baidu');
  assert.equal(await page.locator('[data-public-map-preview]').isVisible(),true);
  assert.equal(await page.evaluate(()=>window.__mapCreates.filter(x=>x==='amap').length),amapCount);
  if(output)await page.screenshot({path:path.join(output,'map-failure-390.png')});
  await page.clock.resume();
  const failedCount=await page.evaluate(()=>window.__mapCreates.length);
  await page.clock.fastForward(13000);
  assert.equal(await page.evaluate(()=>window.__mapCreates.length),failedCount);
  await page.evaluate(()=>window.__failBaidu=false);
  await retry.click();
  await ready();
  assert.equal(await retry.isVisible(),false);
  assert.equal(await page.evaluate(()=>window.__mapCreates.length),failedCount+1);
  for(const placement of ['below','hidden']){
   const before=sdkCalls;
   await page.goto(base+'/__map_fixture__/?placement='+placement);
   await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
   assert.equal(sdkCalls,before);
   if(placement==='hidden')await page.getByText('显示地图',{exact:true}).click();
   else await panel.scrollIntoViewIfNeeded();
   await ready();
   if(placement==='hidden'){
    const toggle=page.getByText('显示地图',{exact:true});
    await toggle.click();
    await toggle.click();
   }else{
    await page.evaluate(()=>scrollTo(0,0));
    await panel.scrollIntoViewIfNeeded();
   }
   assert.deepEqual(await page.evaluate(()=>window.__mapCreates),['baidu']);
   assert.equal(await page.evaluate(()=>window.__watchRequests),0);
   assert.equal(sdkCalls,before+1);
  }

  await page.goto(base+'/manage/');
  const cards=page.locator('[data-map-health]');assert.equal(await cards.count(),2);
  for(let i=0;i<2;i++){
   const card=cards.nth(i);assert.match(await card.locator('[data-health-state]').innerText(),/待检测/);
   await card.locator('[data-health-check]').click();
   await card.locator('[data-health-state]').filter({hasText:'在线'}).waitFor();
  }
  assert.equal(await page.evaluate(()=>window._AMapSecurityConfig?.serviceHost),base+'/_AMapService');
  await page.setViewportSize({width:1440,height:1000});
  if(output)await page.screenshot({path:path.join(output,'manage-1440.png')});
  await page.setViewportSize({width:390,height:844});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
  if(output)await page.screenshot({path:path.join(output,'manage-390.png')});
  const fresh=await browser.newContext();await fresh.route('**/*',route);
  const guest=await fresh.newPage();await guest.goto(base+'/__map_fixture__/');
  assert.equal(await guest.locator('[data-map-provider]').inputValue(),'amap');
  await guest.locator('[data-map-provider]').selectOption('baidu');
  await guest.waitForFunction(()=>!document.querySelector('[data-map-provider]').disabled);
  await guest.waitForFunction(()=>window.__lastMap==='baidu');
  await guest.reload();assert.equal(await guest.locator('[data-map-provider]').inputValue(),'baidu');
  await guest.locator('[data-map-provider]').selectOption('amap');
  await guest.waitForFunction(()=>!document.querySelector('[data-map-provider]').disabled);
  await page.goto(base+'/__map_fixture__/');assert.equal(await picker.inputValue(),'baidu');
  await guest.goto(base+'/accounts/login/?next=/__map_fixture__/');
  await guest.locator('[name=username]').fill(username);await guest.locator('[name=password]').fill(password);
  await Promise.all([guest.waitForNavigation(),guest.getByRole('button',{name:'登录',exact:true}).click()]);
  assert.equal(await guest.locator('[data-map-provider]').inputValue(),'baidu','account preference must win over this browser guest preference');
  assert.deepEqual(errors,[]);
  await fresh.close();await context.close();
  console.log(JSON.stringify({passed:true,sdk:'isolated API contract fixtures, not live provider availability',noRealAI:true}));
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});

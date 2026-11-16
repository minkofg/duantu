/* 少量真实SDK/代理连通；不保存地图截图/HTML/坐标/路径，不允许模型POST。 */
const fs=require('fs'),assert=require('assert/strict'),path=require('path');
const {chromium}=require('C:/Users/JG/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const root='D:/ai/deepseek/毕业设计',out=__dirname,sdkPlugin=process.argv.includes('--sdk-plugin'),resultFile=out+(sdkPlugin?'/T5-真实SDK代理插件连通.json':'/T5-真实SDK最小连通.json');
if(fs.existsSync(resultFile)&&!process.argv.includes('--retry-after-fix')){console.log(fs.readFileSync(resultFile,'utf8'));process.exit(0)}
const read=p=>JSON.parse(fs.readFileSync(p,'utf8').replace(/^\uFEFF/,''));
const metaPath=root+'/docs/实施/证据/T5-本机运行状态.json';
const meta=read(fs.existsSync(metaPath)?metaPath:root+'/docs/实施/证据/T4-本机运行状态.json');
assert.equal(meta.URL,'http://127.0.0.1:8000/','只允许本机验收站点');
assert.equal(path.resolve(meta.CredentialFile).toLowerCase(),path.resolve(root+'/secrets/T2-本地演示登录-20261025-150006.txt').toLowerCase(),'演示凭据路径不符合预期');
const old=read(root+'/docs/实施/证据/T4-真实连通.json');
const cfg=read(root+'/secrets/amap.json'),login=fs.readFileSync(meta.CredentialFile,'utf8');
const username=login.match(/用户名：\s*([^\s]+)/)?.[1],password=login.match(/密码：\s*([^\s]+)/)?.[1];
const privateValues=[cfg.web_service_key,cfg.js_security_code,cfg.js_api_key,password].filter(Boolean);
const redact=text=>privateValues.reduce((v,s)=>v.split(s).join('[redacted]'),String(text)).replace(/([?&](?:key|jscode|token)=)[^&\s]+/gi,'$1[redacted]');
const ev={timeUtc:new Date().toISOString(),realModelCallsAllowed:false,providerPayloadSaved:false,
    mapScreenshotSaved:false,sdkScriptsRequested:0,officialResourceRequests:0,blockedExternal:[],unexpectedPosts:[],pageErrors:[],proxyHttpRequests:0,sdkProxyProtocol:[]};
(async()=>{let browser;try{
 assert(username&&password,'演示登录格式异常');assert(cfg.map_enabled,'在线地图未启用');assert(!cfg.allow_provider_storage,'保存开关超出验收范围');
 browser=await chromium.launch({channel:'msedge',headless:true});const ctx=await browser.newContext({viewport:{width:1440,height:1000}});let sdkGeocodeAllowed=0;
 await ctx.route('**/*',r=>{const req=r.request(),u=new URL(req.url());if(req.url().startsWith(meta.URL)){
   if(sdkPlugin&&u.pathname.endsWith('/v3/geocode/geo')){if(sdkGeocodeAllowed>=1){ev.additionalGeocodeBlocked=(ev.additionalGeocodeBlocked||0)+1;return r.abort()}sdkGeocodeAllowed++;ev.geocodeRequestsAllowed=sdkGeocodeAllowed}
   if(req.method()==='POST'&&!u.pathname.startsWith('/admin/login/')){ev.unexpectedPosts.push(u.pathname);return r.abort()}return r.continue()}
   if(sdkPlugin&&u.hostname==='restapi.amap.com'&&u.pathname.includes('/geocode/')){ev.directSdkServiceBlocked=true;return r.abort()}
   const official=u.protocol==='https:'&&(u.hostname==='amap.com'||u.hostname.endsWith('.amap.com')||u.hostname==='autonavi.com'||u.hostname.endsWith('.autonavi.com'));
   if(!official){ev.blockedExternal.push(u.hostname);return r.abort()}ev.officialResourceRequests++;
   if(u.hostname==='webapi.amap.com'&&u.pathname==='/maps')ev.sdkScriptsRequested++;return r.continue()});
 const page=await ctx.newPage();page.on('pageerror',e=>ev.pageErrors.push(redact(e.message)));const responseChecks=[];
 if(sdkPlugin){page.on('request',req=>{const u=new URL(req.url());if(u.origin===new URL(meta.URL).origin&&u.pathname.startsWith('/maps/_AMapService/')){if(u.pathname.endsWith('/v3/geocode/geo'))ev.proxyHttpRequests++;ev.sdkProxyProtocol.push({path:u.pathname,method:req.method(),parameterNames:[...new Set(u.searchParams.keys())].sort(),publicProtocol:{platform:u.searchParams.get('platform'),s:u.searchParams.get('s'),sdkversion:u.searchParams.get('sdkversion'),logversion:u.searchParams.get('logversion')},callbackIdentifierValid:!u.searchParams.has('callback')||/^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*$/.test(u.searchParams.get('callback'))})}});page.on('response',response=>{const u=new URL(response.url());if(u.origin===new URL(meta.URL).origin&&u.pathname.endsWith('/v3/geocode/geo'))responseChecks.push((async()=>{ev.proxyHttpStatus=response.status();if(response.status()>=400){try{const b=await response.json();ev.proxyLocalCode=String(b.code||b.error||'')}catch{}}})())})}
 await page.goto(meta.URL+'admin/');await page.locator('[name=username]').fill(username);await page.locator('[name=password]').fill(password);await page.locator('input[type=submit]').click();await page.waitForLoadState('networkidle');assert(!page.url().includes('/login/'),'登录未完成');
 assert.equal((await page.goto(meta.URL+`planning/trips/${old.trip_id}/`)).status(),200);
 let html=await page.content();assert(![cfg.web_service_key,cfg.js_security_code].some(k=>k&&html.includes(k)),'PRIVATE_MAP_CREDENTIAL_LEAK');html=null;
 assert.equal(ev.sdkScriptsRequested,0,'页面自动请求SDK');await page.locator('[data-map-load]').click();
 await page.waitForFunction(()=>['ready','failed'].includes(document.querySelector('[data-map-panel]').getAttribute('data-map-state')),null,{timeout:25000});
 ev.mapState=await page.locator('[data-map-panel]').getAttribute('data-map-state');
 ev.mapComplete=ev.mapState==='ready';if(!ev.mapComplete)ev.failureNote=redact(await page.locator('[data-map-status]').innerText());
 assert(ev.mapComplete,'SDK_MAP_NOT_READY');ev.visibleMap=await page.locator('[data-map-canvas]').evaluate(el=>({width:el.clientWidth,height:el.clientHeight,amap:!!el.querySelector('.amap-container'),canvases:el.querySelectorAll('canvas').length}));
 assert(ev.visibleMap.width>0&&ev.visibleMap.height>0,'地图容器不可见');assert(ev.visibleMap.amap||ev.visibleMap.canvases>0,'真实地图DOM缺失');
 if(sdkPlugin){const result=await page.evaluate(()=>new Promise(resolve=>{const timer=setTimeout(()=>resolve({status:'timeout',info:'SDK_PLUGIN_TIMEOUT'}),18000);AMap.plugin('AMap.Geocoder',()=>{const geo=new AMap.Geocoder({city:'长沙市'});geo.getLocation('长沙市',(status,result)=>{clearTimeout(timer);resolve({status,info:typeof result==='string'?result:String(result?.info||'')})})})}));await Promise.all(responseChecks);ev.sdkGeocodeStatus=result.status;ev.sdkGeocodeInfo=redact(result.info);ev.serviceHostConfigured=await page.evaluate(()=>String(window._AMapSecurityConfig?.serviceHost||''));ev.proxyAvailable=result.status==='complete'&&result.info==='OK'&&ev.proxyHttpRequests>0&&!ev.directSdkServiceBlocked;assert(ev.proxyAvailable,'SDK_PLUGIN_PROXY_NOT_CONFIRMED')}
 else{ev.proxyHttpRequests++;const response=await ctx.request.get(meta.URL+'maps/_AMapService/v3/geocode/geo?address='+encodeURIComponent('长沙市')+'&city='+encodeURIComponent('长沙市'),{maxRedirects:0,timeout:12000});ev.proxyHttpStatus=response.status();let body=await response.json();ev.proxyLocalCode=String(body.code||body.error?.code||'');ev.proxyOfficialStatus=String(body.status||'');ev.proxyInfocode=String(body.infocode||'');ev.proxyAvailable=body.status==='1'&&body.infocode==='10000';body=null;assert(ev.proxyAvailable,'SDK_PROXY_NOT_CONFIRMED')}
 assert.equal(ev.unexpectedPosts.length,0);assert.equal(ev.pageErrors.length,0);ev.passed=true;
}catch(e){ev.passed=false;ev.error=redact(e.message);process.exitCode=1;}
finally{if(browser)await browser.close();fs.writeFileSync(resultFile,redact(JSON.stringify(ev,null,2)));console.log(redact(JSON.stringify(ev)))}})();

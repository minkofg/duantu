const {chromium}=require('C:/Users/JG/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
(async()=>{const b=await chromium.launch({channel:'msedge',headless:true});try{
  const p=await b.newPage({viewport:{width:1440,height:1000}});
  await p.route('**/*',r=>r.request().url().startsWith('http://127.0.0.1:8000/')?r.continue():r.abort());
  const r=await p.goto('http://127.0.0.1:8000/');
  await p.screenshot({path:__dirname+'/T5-frontend-home-before.png',fullPage:false});
  console.log(JSON.stringify({status:r.status(),title:await p.title(),links:await p.locator('main a').allTextContents()}));
}finally{await b.close()}})().catch(e=>{console.error(e.message);process.exitCode=1});

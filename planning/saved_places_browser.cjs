const assert=require('node:assert/strict');
const path=require('node:path');
const fs=require('node:fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE || require.resolve('playwright',{paths:[process.cwd(),__dirname]}));
const [base,username,password,out,detailPath]=process.argv.slice(2);
(async()=>{
  fs.mkdirSync(out,{recursive:true});
  const browser=await chromium.launch({channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge',headless:true});
  try{
    const page=await browser.newPage({viewport:{width:1440,height:1000}});
    const errors=[];
    page.on('pageerror',e=>errors.push(String(e)));
    await page.route('**/*',r=>new URL(r.request().url()).origin===base?r.continue():r.abort());
    const posts=[];
    page.on('response',response=>{if(response.request().method()==='POST') posts.push({path:new URL(response.url()).pathname,status:response.status()})});
    const click=async button=>{
      try{return await Promise.all([page.waitForNavigation(),button.click()])}
      catch(error){
        const form=await page.evaluate(()=>{
          const form=document.querySelector('.save-place-form');
          return form?{action:form.getAttribute('action'),method:form.method,valid:form.checkValidity(),
            html:form.outerHTML.replace(/(name="csrfmiddlewaretoken" value=")[^"]+/g,'$1<redacted>')}:null;
        });
        console.error(JSON.stringify({url:page.url(),posts,form}));
        await page.screenshot({path:path.join(out,'failure.png')});
        throw error;
      }
    };
    async function capture(name){
      for(const width of [1440,390]){
        await page.setViewportSize({width,height:width===390?844:1000});
        assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,name+' overflow');
        await page.screenshot({path:path.join(out,name+'-'+width+'.png'),fullPage:false});
      }
    }
    await page.goto(base+'/accounts/login/?next='+encodeURIComponent(detailPath));
    await page.locator('[name=username]').fill(username);
    await page.locator('[name=password]').fill(password);
    await click(page.getByRole('button',{name:'登录',exact:true}));
    await page.goto(base+detailPath);
    await click(page.getByRole('button',{name:'收藏湖南烈士公园',exact:true}));
    assert.equal(new URL(page.url()).pathname,detailPath);
    assert.equal(await page.getByRole('button',{name:'取消收藏湖南烈士公园',exact:true}).getAttribute('aria-pressed'),'true');
    await capture('saved-detail');
    await page.goto(base+'/catalog/?q='+encodeURIComponent('烈士'));
    assert.equal(await page.getByRole('button',{name:'取消收藏湖南烈士公园',exact:true}).getAttribute('aria-pressed'),'true');
    await capture('saved-discover');
    await page.goto(base+'/');
    assert.equal(await page.getByRole('button',{name:'取消收藏湖南烈士公园',exact:true}).getAttribute('aria-pressed'),'true');
    await capture('saved-home');
    const savedLink=page.getByRole('link',{name:'我的收藏',exact:true});
    if(!await savedLink.isVisible()) await page.getByRole('button',{name:'展开导航',exact:true}).click();
    await click(savedLink);
    assert.equal(await page.getByRole('button',{name:'设为必去',exact:true}).count(),0);
    assert.equal(await page.locator('.wishlist-item').count(),1);
    await capture('saved-list');
    await click(page.getByRole('button',{name:'用收藏规划 →',exact:true}));
    assert.match(page.url(),/\/planning\/assistant\/$/);
    assert.match(await page.locator('.assistant-bubble-reply').last().innerText(),/收藏|候选/);
    assert.equal(await page.getByRole('list',{name:'候选景点'}).getByRole('listitem').count(),1);
    await capture('saved-import');
    async function send(text){
      await page.locator('[name=message]').fill(text);
      const key=await page.locator('[data-assistant-composer] [name=request_key]').inputValue();
      const pending=page.waitForResponse(response=>response.request().method()==='POST'&&response.url()===page.url());
      await page.getByRole('button',{name:'发送给助手',exact:true}).click();
      const response=await pending;
      assert.equal(response.status(),200);
      await page.waitForFunction(previous=>{
        const form=document.querySelector('[data-assistant-composer]');
        return form&&form.elements.request_key.value!==previous&&!form.hasAttribute('aria-busy');
      },key);
    }
    await send('11月21日从五一广场出发，上午9点走，晚上6点返回，单人门票预算100元。');
    await send('按我收藏的景点安排。');
    assert.equal(await page.getByRole('list',{name:'候选景点'}).getByRole('listitem').count(),1);
    await send('湖南烈士公园必须去。');
    await click(page.getByRole('button',{name:'确认并生成路线',exact:true}));
    await page.getByRole('button',{name:'使用这条路线',exact:true}).waitFor();
    await capture('saved-route');
    await click(page.getByRole('button',{name:'使用这条路线',exact:true}));
    await page.getByRole('button',{name:'开始行程',exact:true}).waitFor();
    await page.goto(base+'/planning/candidates/');
    await click(page.getByRole('button',{name:'取消收藏',exact:true}));
    assert.match(await page.locator('.wishlist-empty').innerText(),/还没有收藏/);
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({passed:true,widths:[1440,390],bookmarks:'add/import/remove',route:'generated and adopted',screenshots:out}));
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});

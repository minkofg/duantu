const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || require.resolve('playwright', {paths:[process.cwd(), __dirname]}));
const [base, username, password, output] = process.argv.slice(2);
(async () => {
  fs.mkdirSync(output, {recursive:true});
  const browser = await chromium.launch({channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:1000}});
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    await page.route('**/*', route => new URL(route.request().url()).origin === base ? route.continue() : route.abort());
    await page.goto(base + '/accounts/login/?next=/planning/assistant/');
    await page.locator('[name=username]').fill(username);
    await page.locator('[name=password]').fill(password);
    await Promise.all([page.waitForNavigation(),page.getByRole('button',{name:'登录',exact:true}).click()]);
    async function send(message, count) {
      await page.locator('[name=message]').fill(message);
      await Promise.all([page.waitForNavigation(),page.getByRole('button',{name:'发送给助手',exact:true}).click()]);
      assert.equal(await page.locator('.assistant-bubble-reply').count(), count, 'Each turn needs a visible reply');
      return page.locator('.assistant-bubble-reply').last().innerText();
    }
    async function capture(name) {
      for (const width of [1440,390]) {
        await page.setViewportSize({width,height:width===390?844:1000});
        assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
        assert.equal(await page.locator('[name=message]').isVisible(),true);
        await page.locator('.assistant-bubble-reply').last().scrollIntoViewIfNeeded();
        await page.screenshot({path:path.join(output,name+'-'+width+'.png'),fullPage:false});
      }
    }
    await send('11月21日到23日从五一广场自驾，住五一广场附近，首日8点出发，最后一天晚上9点返回，单人门票预算100元，想去烈士公园。',1);
    let reply = await send('顺便查下动物园门票，再把最后返回改成八点半。',2);
    assert.match(reply,/20:30/); assert.match(reply,/长沙生态动物园/); assert.match(reply,/40\.00/);
    assert.match(await page.locator('.assistant-place').innerText(),/40\.00/);
    await capture('mixed-query');
    reply = await send('顺便查下动物园门票，再把最后返回改成八点半。',3);
    assert.match(reply,/40\.00/);
    await page.reload();
    assert.equal(await page.locator('.assistant-bubble-reply').count(),3);
    assert.match(await page.locator('.assistant-bubble-reply').last().innerText(),/40\.00/);
    reply = await send('你先说说为什么这么安排。',4);
    assert.match(reply,/08:00/); assert.match(reply,/09:00/); assert.match(reply,/18:00/); assert.match(reply,/默认/);
    assert.doesNotMatch(reply,/每天8点/);
    await capture('explain-times');
    reply = await send('预算两个人一共300，包括酒店和油费。',5);
    assert.doesNotMatch(reply,/折算|150/); assert.match(reply,/门票/);
    await capture('budget-question');
    reply = await send('酒店和油费不用管，单人门票预算150元。',6);
    assert.match(reply,/150/);
    reply = await send('两个人预算一共300元，改坐地铁。',7);
    assert.match(reply,/单人标准成人门票/);
    assert.match(reply,/暂不支持地铁/);
    assert.match(await page.locator('.assistant-plan-card').innerText(),/150 元/);
    await page.goto(base + '/planning/assistant/');
    assert.match(await page.locator('.assistant-bubble-reply').last().innerText(),/暂不支持地铁/);
    await capture('capability-boundary');
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({passed:true,turns:7,widths:[1440,390],screenshots:output,model:'recorded tool responses, no paid API'}));
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});

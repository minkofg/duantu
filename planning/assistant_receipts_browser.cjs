const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || require.resolve('playwright', {paths:[process.cwd(), __dirname]}));
const [base, username, password, output, mode, extraUrl] = process.argv.slice(2);
(async () => {
  fs.mkdirSync(output, {recursive:true});
  const browser = await chromium.launch({channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless:true});
  try {
    const width = (mode?.startsWith('t20') || mode?.startsWith('t22') || mode?.startsWith('uat3') || mode === 't21') ? Number(process.argv[8]) : 1440;
    const page = await browser.newPage({viewport:{width,height:1000}, javaScriptEnabled: !mode?.endsWith('-nojs')});
    const errors = [];
    const consoleErrors = [];
    const failedResponses = [];
    let abortedExternal = 0;
    page.on('pageerror', error => errors.push(String(error)));
    page.on('console', msg => {
      if (msg.type() !== 'error') return;
      const text = msg.text();
      if (abortedExternal > 0 && text === 'Failed to load resource: net::ERR_FAILED') return;
      consoleErrors.push(text);
    });
    page.on('response', response => {
      const parsed = new URL(response.url());
      if (parsed.origin === base && parsed.pathname !== '/favicon.ico' && response.status() >= 400) {
        failedResponses.push(`${response.status()} ${parsed.pathname}`);
      }
    });
    await page.route('**/*', route => {
      if (new URL(route.request().url()).origin === base) return route.continue();
      abortedExternal += 1;
      return route.abort();
    });
    const assertClean = () => {
      assert.deepEqual(errors, [], `unexpected pageerror: ${errors.join('; ')}`);
      assert.deepEqual(consoleErrors, [], `unexpected console.error: ${consoleErrors.join('; ')}`);
      assert.deepEqual(failedResponses, [], `unexpected 4xx/5xx responses: ${failedResponses.join('; ')}`);
    };
    if (mode?.startsWith('t20') || mode?.startsWith('t22') || mode?.startsWith('uat3')) {
      await page.context().addCookies([{name:'sessionid', value:extraUrl, url:base}]);
      await page.goto(base + '/planning/assistant/');
    } else {
      await page.goto(base + '/accounts/login/?next=/planning/assistant/');
      await page.locator('[name=username]').fill(username);
      await page.locator('[name=password]').fill(password);
      await Promise.all([page.waitForNavigation(),page.getByRole('button',{name:'登录',exact:true}).click()]);
    }
    async function submitPartial(button) {
      if (mode?.endsWith('-nojs')) return Promise.all([page.waitForNavigation(), button.click()]);
      const key = await page.locator('[data-assistant-composer] [name=request_key]').inputValue();
      const pending = page.waitForResponse(response => response.request().method() === 'POST'
        && response.url() === page.url());
      await button.click();
      const response = await pending;
      assert.equal(response.status(), 200);
      assert.equal(response.headers()['cache-control'], 'no-store');
      await page.waitForFunction(previous => {
        const form = document.querySelector('[data-assistant-composer]');
        return form && form.elements.request_key.value !== previous && !form.hasAttribute('aria-busy');
      }, key);
      return response.json();
    }
    async function send(message, count) {
      await page.locator('[name=message]').fill(message);
      await submitPartial(page.getByRole('button',{name:'发送给助手',exact:true}));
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
    if (mode?.startsWith('uat3')) {
      const candidate = page.locator('[data-place-code="CS-REAL-32"]');
      const excluded = page.locator('[data-excluded-place-code="CS-REAL-32"]');
      const toggle = page.locator('[data-assistant-details-toggle]');
      if (await toggle.isVisible() && await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
      const posts = [];
      page.on('response', response => { if (response.request().method() === 'POST') posts.push(response.status()); });
      assert.equal(await candidate.isVisible(), true);
      await submitPartial(candidate.locator('[data-assistant-action=card_remove_place]'));
      assert.equal(await candidate.count(), 0);
      assert.equal(await excluded.isVisible(), true);
      assert.equal(await page.getByRole('heading', {name:'本次已排除',exact:true}).isVisible(), true);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      await page.screenshot({path:path.join(output,mode+'-'+width+'-excluded.png'),fullPage:true});
      await page.reload();
      assert.equal(await excluded.isVisible(), true);
      await submitPartial(excluded.locator('[data-assistant-action=card_restore_place]'));
      assert.equal(await excluded.count(), 0);
      assert.equal(await candidate.isVisible(), true);
      assert.match(await page.locator('[data-assistant-card-notice]').innerText(), /已恢复.*到候选清单/);
      await page.reload();
      assert.equal(await candidate.isVisible(), true);
      assert.equal(await excluded.count(), 0);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      assert.deepEqual(posts, mode.endsWith('-nojs') ? [302,302] : [200,200]);
      await page.screenshot({path:path.join(output,mode+'-'+width+'-restored.png'),fullPage:true});
      assertClean();
      console.log(JSON.stringify({passed:true,mode,width,posts,paidCalls:0}));
      return;
    }
    if (mode?.startsWith('t22')) {
      const row = page.locator('[data-place-code="CS-REAL-04"]');
      const cancel = row.locator('[data-assistant-action=card_cancel_reservation]');
      const toggle = page.locator('[data-assistant-details-toggle]');
      if (await toggle.isVisible() && await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
      assert.match(await row.innerText(), /已预约 · 日期待确认/);
      assert.equal(await cancel.isVisible(), true);
      assert.equal(await row.locator('[data-assistant-action=card_confirm_reservation]').count(), 0);
      assert.match(await page.locator('main').innerText(), /已记录湖南省博物馆已预约，请补充出游日期/);
      assert.doesNotMatch(await page.locator('main').innerText(), /需预约，目前尚未确认/);
      await page.screenshot({path:path.join(output,mode+'-'+width+'-before.png'), fullPage:true});
      const posts = [];
      page.on('response', response => {
        if (response.request().method() === 'POST') posts.push(response.status());
      });
      await submitPartial(cancel);
      assert.equal(await cancel.count(), 0);
      assert.doesNotMatch(await row.innerText(), /已预约 · 日期待确认/);
      assert.match(await page.locator('[data-assistant-card-notice]').innerText(), /已取消「湖南省博物馆」的预约确认/);
      await page.reload();
      assert.equal(await cancel.count(), 0);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      assert.deepEqual(posts, mode.endsWith('-nojs') ? [302] : [200]);
      await page.screenshot({path:path.join(output,mode+'-'+width+'-after.png'), fullPage:true});
      assertClean();
      console.log(JSON.stringify({passed:true,mode,width,posts,paidCalls:0}));
      return;
    }
    if (mode === 't21') {
      const composer = page.locator('[data-assistant-composer]');
      const sendButton = composer.locator('button[type=submit]');
      const card = page.locator('.assistant-plan-card');
      const toggle = page.locator('[data-assistant-details-toggle]');
      const storageKey = 'assistant_plan_details_expanded:/planning/assistant/';
      let pageId = await page.evaluate(() => window.__t21PageId = crypto.randomUUID());
      const metadata = async () => ({
        version: Number(await composer.locator('[name=draft_version]').inputValue()),
        key: await composer.locator('[name=request_key]').inputValue(),
      });
      async function checkPartial(button, ok = true) {
        const before = await metadata();
        const data = await submitPartial(button);
        const after = await metadata();
        assert.equal(data.ok, ok);
        assert.equal(after.version, before.version + (ok ? 1 : 0));
        assert.notEqual(after.key, before.key);
        assert.equal(await page.evaluate(() => window.__t21PageId), pageId, 'partial action must not reload');
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
        assertClean();
        return data;
      }
      async function chat(text, locked = false, needsDate = false, needsGenerate = false) {
        await composer.locator('[name=message]').fill(text);
        if (!locked) return checkPartial(sendButton);
        const entry = page.url();
        let entered, release;
        const intercepted = new Promise(resolve => entered = resolve);
        const gate = new Promise(resolve => release = resolve);
        const handler = async route => {
          if (route.request().method() !== 'POST') return route.fallback();
          entered();
          await gate;
          await route.continue();
        };
        await page.route(entry, handler);
        const completion = checkPartial(sendButton);
        await intercepted;
        try {
          const lock = await page.evaluate(() => {
            const forms = [...document.querySelectorAll('[data-assistant-composer], [data-assistant-reset], .assistant-plan-card form, .assistant-attachment form')];
            return {
              forms: forms.length,
              busy: forms.every(form => form.getAttribute('aria-busy') === 'true'),
              disabled: forms.every(form => [...form.querySelectorAll('button[type=submit]')].every(button => button.disabled)),
              dates: [...document.querySelectorAll('.assistant-plan-card select')].every(select => select.disabled),
            };
          });
          assert.ok(lock.forms >= 4);
          assert.deepEqual({busy:lock.busy, disabled:lock.disabled, dates:lock.dates}, {busy:true,disabled:true,dates:true});
          if (needsDate) assert.ok(await card.locator('select').count() > 0);
          if (needsGenerate) assert.equal(await card.locator('[data-assistant-action=generate]').count(), 1);
        } finally {
          release();
          await page.unroute(entry, handler);
        }
        return completion;
      }
      await chat('11月28日到29日，从五一广场出发并住宿，8点出发20点返回，门票预算200元，去湖南省博物馆和湖南烈士公园');
      if (width === 390) {
        await toggle.click();
        assert.equal(await page.evaluate(key => sessionStorage.getItem(key), storageKey), 'false');
      }
      let data = await chat('查一下湖南烈士公园', true, true);
      assert.equal(data.has_place_results, true);
      assert.equal(await page.locator('#assistant-place-title').count(), 1);
      if (width === 390) {
        assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
        assert.equal(await page.locator('[data-assistant-plan-details]').isHidden(), true);
      }
      const beforeRefresh = await metadata();
      await page.reload();
      assert.equal((await metadata()).version, beforeRefresh.version);
      assert.equal(await page.locator('.assistant-bubble-user').count(), 2);
      assert.equal(await page.locator('#assistant-place-title').count(), 1);
      pageId = await page.evaluate(() => window.__t21PageId = crypto.randomUUID());
      if (width === 390) {
        assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
        assert.equal(await page.locator('[data-assistant-plan-details]').isHidden(), true);
        await toggle.click();
      }
      const row = card.locator('[data-place-code="CS-REAL-04"]');
      const dates = row.locator('[name=reservation_date]');
      await composer.locator('[name=message]').fill('正在打字的草稿');
      await dates.evaluate(select => select.add(new Option('invalid', '2026-12-01')));
      await dates.selectOption('2026-12-01');
      data = await checkPartial(row.locator('[data-assistant-action=card_confirm_reservation]'), false);
      assert.match(data.error, /范围内/);
      assert.equal(await composer.locator('[name=message]').inputValue(), '正在打字的草稿');
      await dates.selectOption('2026-11-29');
      data = await checkPartial(row.locator('[data-assistant-action=card_confirm_reservation]'));
      assert.equal(data.can_generate, true);
      assert.match(await row.innerText(), /已确认预约 · 2026-11-29/);
      assert.equal(await composer.locator('[name=message]').inputValue(), '正在打字的草稿');
      if (width === 390) await toggle.click();
      data = await chat('还有什么参观注意事项？', true, false, true);
      assert.equal(data.has_place_results, false);
      assert.equal(await page.locator('#assistant-place-title').count(), 0);
      if (width === 390) assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
      data = await chat('查一下我的行程');
      assert.equal(data.has_trip_results, true);
      data = await chat('继续说说参观注意事项');
      assert.equal(data.has_trip_results, false);
      assert.equal(await page.locator('#assistant-trips-title').count(), 0);
      const planned = await metadata();
      await page.reload();
      assert.equal((await metadata()).version, planned.version);
      assert.equal(await page.locator('.assistant-bubble-user').count(), 5);
      if (width === 390) assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
      await page.screenshot({path:path.join(output, `t21-draft-${width}.png`), fullPage:true});
      await Promise.all([page.waitForNavigation(), card.locator('[data-assistant-action=generate]').click()]);
      assert.match(page.url(), /\/multiday\/\d+\/$/);
      const summary = page.locator('.route-summary-facts');
      assert.match(await summary.innerText(), /原起点\s+五一广场附近/);
      assert.match(await summary.innerText(), /住宿地\s+五一广场附近/);
      assert.doesNotMatch(await page.locator('main').innerText(), /研究预设市区出发点/);
      for (const stage of await page.locator('.multiday-stage').all()) {
        assert.match(await stage.innerText(), /从 五一广场附近 出发.*到达 五一广场附近/);
      }
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      await page.screenshot({path:path.join(output, `t21-generated-${width}.png`), fullPage:true});
      await page.goto(base + extraUrl);
      pageId = await page.evaluate(() => window.__t21PageId = crypto.randomUUID());
      data = await chat('我在起点，帮我调整剩余路线');
      assert.equal(data.has_adjustment, true);
      await composer.locator('[name=message]').fill('未发送的执行输入');
      data = await checkPartial(page.locator('[data-assistant-close-adjust] button'));
      assert.equal(data.has_adjustment, false);
      assert.equal(await page.locator('[data-assistant-adjustment]').count(), 0);
      assert.equal(await composer.locator('[name=message]').inputValue(), '未发送的执行输入');
      await page.reload();
      assert.equal(await page.locator('[data-assistant-adjustment]').count(), 0);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      assertClean();
      console.log(JSON.stringify({passed:true,mode,width,model:'MockTransport, no paid API'}));
      return;
    }
    if (mode?.startsWith('t20')) {
      const posts = [];
      page.on('response', response => {
        if (response.request().method() === 'POST') posts.push(response.status());
      });
      const row = page.locator('[data-place-code="CS-REAL-04"]');
      const dateSelect = row.locator('[name=reservation_date]');
      assert.equal(await dateSelect.inputValue(), '');
      assert.equal(await dateSelect.getAttribute('required'), '');
      assert.equal(await dateSelect.locator('option').first().innerText(), '请选择预约日期');
      assert.equal(await dateSelect.locator('option').first().isDisabled(), true);
      assert.equal(await dateSelect.evaluate(select => select.validity.valueMissing), true);
      await row.locator('[data-assistant-action=card_confirm_reservation]').click();
      assert.deepEqual(posts, [], 'Empty date must be rejected before POST');
      assert.deepEqual(await dateSelect.locator('option').evaluateAll(options => options.map(o => o.value)),
        ['','2026-11-28','2026-11-29','2026-11-30']);
      assert.equal(await row.locator('[data-assistant-action=card_cancel_reservation]').count(), 1);
      assert.equal(await page.locator('button[name=action]').count(), 0);
      await dateSelect.evaluate(select => select.add(new Option('invalid', '2026-12-01')));
      await dateSelect.selectOption('2026-12-01');
      await submitPartial(row.locator('[data-assistant-action=card_confirm_reservation]'));
      assert.match(await page.locator('main').innerText(), /预约日期须在行程日期范围内/);
      await page.reload();
      assert.doesNotMatch(await page.locator('main').innerText(), /预约日期须在行程日期范围内/);
      await dateSelect.selectOption('2026-11-30');
      await submitPartial(row.locator('[data-assistant-action=card_confirm_reservation]'));
      assert.match(await page.locator('[data-assistant-card-notice]').innerText(), /2026-11-30/);
      assert.match(await page.locator('[data-assistant-card-notice]').innerText(), /闭馆/);
      assert.equal(await page.locator('.assistant-bubble-user').count(), 1);
      await page.locator('[name=message]').fill('保留这段输入');
      await page.locator('[data-assistant-composer] [name=draft_version]').evaluate(input => input.value = '-1');
      await submitPartial(page.locator('[data-assistant-composer] button[type=submit]'));
      assert.match(await page.locator('main').innerText(), /草稿版本 draft_version 缺失或无效/);
      assert.equal(await page.locator('[name=message]').inputValue(), '保留这段输入');
      await page.reload();
      assert.doesNotMatch(await page.locator('main').innerText(), /草稿版本 draft_version 缺失或无效/);
      assert.equal(await page.locator('[name=message]').inputValue(), '');
      assert.deepEqual(posts, mode === 't20-nojs' ? [302,302,302] : [200,200,200]);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      await page.screenshot({path:path.join(output,mode+'-'+width+'.png'), fullPage:true});
      assertClean();
      console.log(JSON.stringify({passed:true, mode, width, posts}));
      return;
    }
    if (mode === 't15') {
      let reply = await send('28号从五一广场08:30出发晚上8点回来，去湖南博物馆、长沙世界之窗和湖南烈士公园，不去长沙市靖港古镇，预算300元', 1);
      assert.match(reply, /建议途中适当休息/);
      const card = page.locator('.assistant-plan-card');
      assert.match(await card.innerText(), /08:30/);
      assert.match(await card.innerText(), /20:00/);
      reply = await send('酒店预算400元', 2);
      assert.match(reply, /单人门票预算/);
      assert.doesNotMatch(reply, /错误成功声称/);
      await capture('t15-budget-held');
      reply = await send('门票预算1w', 3);
      assert.match(reply, /10000/);
      assert.match(reply, /参观请带好证件/);
      assert.doesNotMatch(reply, /错误成功声称/);
      await send('湖南博物馆28号已经预约好了，剩下的帮我安排不用预约的景点', 4);
      assert.match(await page.locator('[data-place-code="CS-REAL-04"]').innerText(), /已确认预约/);
      await send('再推荐几个', 5);
      const codes = await page.locator('.assistant-plan-places > li').evaluateAll(rows => rows.map(row => row.dataset.placeCode));
      assert.ok(codes.length > 3);
      assert.ok(codes.includes('CS-REAL-10'));
      assert.ok(!codes.includes('CS-REAL-08'));
      await capture('t15-recommend');
      reply = await send('后天回来', 6);
      assert.match(reply, /11月30日返程/);
      assert.doesNotMatch(reply, /错误成功声称/);
      await page.reload();
      assert.equal(await page.locator('.assistant-bubble-reply').last().innerText(), reply);
      await capture('t15-relative-return');
      assertClean();
      console.log(JSON.stringify({passed:true, mode:'t15', widths:[1440,390], model:'MockTransport, no paid API'}));
      return;
    }
    if (mode === 't13') {
      await send('28号去湖南省博物馆，预算100元', 1);
      let reply = await send('预算改成200，湖南博物馆已预约，查下动物园门票，带孩子参观要注意什么？', 2);
      const layers = ['已更新', '已确认预约', '还需要', '长沙生态动物园', '带孩子参观时'];
      const positions = layers.map(text => {
        assert.ok(reply.includes(text), text);
        return reply.indexOf(text);
      });
      assert.deepEqual(positions, [...positions].sort((a,b) => a-b));
      await capture('t13-layered');
      await page.reload();
      assert.equal(await page.locator('.assistant-bubble-reply').last().innerText(), reply);
      reply = await send('解释一下当前安排，顺便把预算改成250', 3);
      for (const text of ['已更新', '250', '还需要', '参观中可以适当休息']) assert.ok(reply.includes(text), text);
      assert.doesNotMatch(reply, /生成后才能看到具体路线/);
      assert.equal(await page.locator('button[data-assistant-action=generate]').count(), 0);
      await capture('t13-mixed-explanation');
      reply = await send('解释一下当前安排。', 4);
      assert.match(reply, /生成后才能看到具体路线/);
      assert.match(reply, /250/);
      assert.doesNotMatch(reply, /模型错误/);
      await capture('t13-read-only');
      assertClean();
      console.log(JSON.stringify({passed:true, mode:'t13', widths:[1440,390], model:'MockTransport, no paid API'}));
      return;
    }
    if (mode === 't14') {
      const card = page.getByRole('region', { name: '出游安排' });
      const museumRow = page.locator('[data-place-code="CS-REAL-04"]');
      const generateBtn = page.locator('button[data-assistant-action=generate]');

      // 0. Verify pageshow behavior on welcome screen: keeps welcome hidden when real turns exist,
      //    and restores welcome only when no real turns exist.
      const pageshowCheck = await page.evaluate(() => {
        const transcript = document.querySelector('[data-assistant-transcript]');
        const welcome = transcript?.querySelector('[data-assistant-welcome]');
        if (!transcript || !welcome) return { ok: false, reason: 'missing welcome on initial screen' };
        const fakeTurn = document.createElement('p');
        fakeTurn.className = 'assistant-bubble assistant-bubble-user';
        fakeTurn.textContent = '已存在的真实对话';
        transcript.append(fakeTurn);
        welcome.hidden = true;
        window.dispatchEvent(new Event('pageshow'));
        const hiddenWithTurns = welcome.hidden;
        fakeTurn.remove();
        window.dispatchEvent(new Event('pageshow'));
        const visibleWithoutTurns = !welcome.hidden;
        return { ok: hiddenWithTurns && visibleWithoutTurns, hiddenWithTurns, visibleWithoutTurns };
      });
      assert.deepEqual(pageshowCheck, { ok: true, hiddenWithTurns: true, visibleWithoutTurns: true },
        'pageshow must keep welcome hidden when turns exist and restore it only when empty');

      // 1. Cross-day lodging overlaps with a must-visit attraction: card still shows it with remove button.
      const reply = await send('11月28日到29日从五一广场出发，住在湖南省博物馆附近，早上8点出发晚上8点回来，预算200元，湖南省博物馆必去，再去湖南烈士公园', 1);
      assert.match(reply, /湖南省博物馆/);
      assert.match(reply, /住宿参考点/);
      assert.match(reply, /移除/);
      assert.equal(await museumRow.count(), 1, 'overlapping place must stay visible in plan card');
      assert.equal(await generateBtn.count(), 0, 'generation must be blocked while lodging overlaps candidate');
      const removeBtn = card.getByRole('button', { name: '移除湖南省博物馆', exact: true });
      assert.equal(await removeBtn.isVisible(), true);
      await capture('t14-lodging-overlap');

      // 2. Remove overlapping attraction directly from card, unlocking generation.
      await submitPartial(removeBtn);
      assert.equal(await museumRow.count(), 0);
      assert.match(await page.locator('[data-assistant-card-notice]').innerText(), /已移除「湖南省博物馆」/);
      assert.equal(await generateBtn.count(), 1);
      assert.equal(await generateBtn.isEnabled(), true);
      await capture('t14-lodging-resolved');

      // 3. Browser back / pageshow must not resurrect welcome card when transcript already has turns.
      await Promise.all([page.waitForNavigation(), card.getByRole('link', { name: '湖南烈士公园' }).first().click()]);
      await Promise.all([page.waitForNavigation(), page.goBack()]);
      assert.match(page.url(), /\/planning\/assistant\/$/);
      assert.equal(await page.locator('[data-assistant-welcome]').count(), 0);
      assert.equal(await page.locator('.assistant-bubble-user').count(), 1);
      assert.equal(await generateBtn.isDisabled(), false);

      // 4. Generate cross-day plan successfully.
      await Promise.all([page.waitForNavigation(), generateBtn.click()]);
      assert.match(page.url(), /\/multiday\/\d+\/$/);
      await capture('t14-multiday-detail').catch(() => {});
      for (const width of [1440, 390]) {
        await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      }

      // 5. In-progress trip adjustment form participates in global submit mutual lock in both viewports.
      assert.ok(extraUrl, 'in-progress trip assistant URL is required for t14');
      await page.goto(base + extraUrl);
      await send('我现在在起点，帮我调整剩余路线', 1);
      let turnCount = 1;
      for (const width of [1440, 390]) {
        await page.setViewportSize({width, height: width === 390 ? 844 : 1000});
        const close = page.locator('[data-assistant-close-adjust] button');
        assert.equal(await close.isVisible(), true);
        await submitPartial(close);
        assert.equal(await page.locator('[data-assistant-adjustment]').count(), 0);
        assert.equal(await page.locator('.assistant-bubble-reply').count(), turnCount);
        await page.reload();
        assert.equal(await page.locator('[data-assistant-adjustment]').count(), 0);
        await send('继续调整剩余路线', ++turnCount);
        assert.equal(await page.locator('[data-assistant-adjustment]').count(), 1);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      }
      await send('先聊聊参观注意事项', ++turnCount);
      assert.equal(await page.locator('[data-assistant-adjustment]').count(), 0);
      await send('再继续调整剩余路线', ++turnCount);
      const adjustForm = page.locator('[data-assistant-adjustment] form[data-busy-form]');
      await adjustForm.waitFor();
      for (const width of [1440, 390]) {
        await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
        await page.screenshot({ path: path.join(output, `t14-adjust-${width}.png`), fullPage: false });
      }
      await page.evaluate(() => {
        sessionStorage.removeItem('__adjustLockCheck');
        const form = document.querySelector('[data-assistant-adjustment] form[data-busy-form]');
        form?.addEventListener('submit', () => {
          sessionStorage.setItem('__adjustLockCheck', JSON.stringify({
            composerDisabled: Boolean(document.querySelector('[data-assistant-composer] button[type="submit"]')?.disabled),
            composerBusy: document.querySelector('[data-assistant-composer]')?.getAttribute('aria-busy'),
            adjustDisabled: Boolean(form.querySelector('button[type="submit"]')?.disabled),
            adjustBusy: form.getAttribute('aria-busy'),
          }));
        }, { once: true });
      });
      await Promise.all([page.waitForNavigation(), adjustForm.locator('button[type="submit"]').click()]);
      const lockState = await page.evaluate(() => JSON.parse(sessionStorage.getItem('__adjustLockCheck') || 'null'));
      assert.deepEqual(lockState, {
        composerDisabled: true,
        composerBusy: 'true',
        adjustDisabled: true,
        adjustBusy: 'true',
      }, 'execution adjustment form must lock itself and composer on submit');
      for (const width of [1440, 390]) {
        await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      }
      assertClean();
      console.log(JSON.stringify({passed:true,mode:'t14',widths:[1440,390],model:'MockTransport, no paid API'}));
      return;
    }
    if (mode === 't11') {
      const codes = () => page.locator('.assistant-plan-places > li[data-place-code]').evaluateAll(rows => rows.map(row => row.dataset.placeCode));
      const museum = page.locator('[data-place-code="CS-REAL-04"]');
      await send('28号到29号，从五一广场出发并住宿，7点出发22点返回，预算220元，去湖南省博物馆和长沙世界之窗，博物馆必去，不去长沙生态动物园',1);
      const original = await codes();
      await send('其他你来推荐',2);
      const supplemented = await codes();
      assert.ok(original.every(code => supplemented.includes(code)));
      assert.ok(supplemented.length > original.length);
      assert.ok(!supplemented.includes('CS-REAL-10'));
      await capture('t11-recommend');
      await send('换一批推荐',3);
      const replaced = await codes();
      assert.ok(replaced.includes('CS-REAL-04'));
      assert.ok(!replaced.includes('CS-REAL-10'));
      assert.ok(supplemented.filter(code => code !== 'CS-REAL-04').every(code => !replaced.includes(code)));
      assert.match(await museum.innerText(),/必去/);
      await capture('t11-replace');
      await send('全部都预约了',4);
      assert.match(await museum.innerText(),/已预约 · 日期待确认/);
      await send('取消湖南省博物馆的预约',5);
      assert.match(await museum.innerText(),/需预约 · 尚未确认/);
      assert.doesNotMatch(await museum.innerText(),/已预约 · 日期待确认|已确认预约/);
      assert.equal(await page.locator('button[data-assistant-action=generate]').count(),0);
      await page.reload();
      assert.match(await museum.innerText(),/需预约 · 尚未确认/);
      await capture('t11-cancel-undated');
      assert.deepEqual(errors,[]);
      console.log(JSON.stringify({passed:true,turns:5,widths:[1440,390],model:'MockTransport, no paid API'}));
      return;
    }
    if (mode === 't10') {
      await send('11月28号出发，30号回来，从五一广场出发，早上七点出发，晚上十点回来，长沙博物馆必去',1);
      const reply = await send('预算1w，住宿也在五一广场附近，全部都已经预约，湖南博物馆预约在28号早上八点，长沙博物馆预约在30号早上十点',2);
      for (const text of ['长沙博物馆','2026-11-30','周一','闭馆','更换预约日期','取消必去']) assert.ok(reply.includes(text),text);
      assert.doesNotMatch(reply,/还需要单人门票预算/);
      assert.match(await page.locator('.assistant-plan-card').innerText(),/10000/);
      assert.equal(await page.locator('button[data-assistant-action=generate]').count(),0);
      await capture('t10-closed-booking');
      await page.reload();
      assert.match(await page.locator('.assistant-bubble-reply').last().innerText(),/周一.*闭馆/);
      assert.deepEqual(errors,[]);
      console.log(JSON.stringify({passed:true,turns:2,widths:[1440,390],model:'recorded tool responses, no paid API'}));
      return;
    }
    if (mode === 't9') {
      let reply = await send('从五一广场附近出发，早上七点出发，后天晚上十点前回来，预算1w，景点选择长沙博物馆和湖南省博物馆，其他景点你来推荐',1);
      assert.doesNotMatch(reply,/还需要单人门票预算|预约偏好/);
      assert.match(await page.locator('.assistant-plan-card').innerText(),/10000/);
      assert.match(reply,/11月30日返程/);
      await capture('t9-original-replay');
      reply = await send('住在五一广场附近，改成只去湖南烈士公园，其他不变',2);
      assert.doesNotMatch(reply,/预约偏好|兴趣偏好/);
      assert.equal(await page.locator('button[data-assistant-action=generate]').isEnabled(),true);
      await capture('t9-optional-ready');
      reply = await send('酒店预算400元',3);
      assert.match(reply,/单人门票预算/);
      assert.match(reply,/不含住宿、餐饮和交通/);
      assert.equal(await page.locator('button[data-assistant-action=generate]').count(),0);
      assert.match(await page.locator('.assistant-plan-status').innerText(),/待补充/);
      await capture('t9-budget-clarification');
      assert.deepEqual(errors,[]);
      console.log(JSON.stringify({passed:true,turns:3,widths:[1440,390],model:'recorded tool responses, no paid API'}));
      return;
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
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({passed:true,turns:6,widths:[1440,390],screenshots:output,model:'recorded tool responses, no paid API'}));
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});

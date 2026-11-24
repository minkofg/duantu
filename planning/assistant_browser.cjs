const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || require.resolve('playwright', { paths: [process.cwd(), __dirname] }));
const [base, username, password, bookingViewport] = process.argv.slice(2);

(async () => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless: true });
  try {
    const width = bookingViewport ? Number(bookingViewport) : 1440;
    const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 900 } });
    page.setDefaultTimeout(10000);
    await page.route('**/*', route => new URL(route.request().url()).origin === base
      ? route.continue() : route.abort());
    const submit = (button) => Promise.all([page.waitForNavigation(), button.click()]);
    const field = name => page.locator(`[name="${name}"]`);
    const action = name => page.locator(`button[name="action"][value="${name}"]`);

    async function checkSubmissionLocks() {
      const actions = ['message', 'generate', 'reset'];
      const keys = await Promise.all(actions.map(name => action(name).locator('..')
        .locator('[name="request_key"]').inputValue()));
      assert.equal(new Set(keys).size, 3);
      const assistantUrl = page.url();
      const acknowledge = route => {
        if (route.request().method() !== 'POST') return route.continue();
        return route.fulfill({ status: 204 });
      };
      // Observe the lock when the browser serializes the native form, before the response arrives.
      await page.evaluate(() => {
        document.querySelectorAll('[data-assistant-submit]').forEach(form => {
          form.addEventListener('formdata', () => {
            const disabled = [...document.querySelectorAll('[data-assistant-submit] button:disabled')];
            window.submittedAssistantState = {
              readOnly: document.querySelector('textarea[name="message"]').readOnly,
              disabled: disabled.map(button => button.value).sort(),
            };
          });
        });
      });
      await page.route(assistantUrl, acknowledge);
      try {
        for (const active of actions) {
          await field('message').fill('继续规划');
          if (active === 'reset') page.once('dialog', dialog => dialog.accept());
          const [response] = await Promise.all([
            page.waitForResponse(res => res.url() === assistantUrl && res.request().method() === 'POST'),
            action(active).click(),
          ]);
          assert.equal(new URLSearchParams(response.request().postData()).get('action'), active);
          const locked = await page.evaluate(() => window.submittedAssistantState);
          assert.equal(locked.readOnly, true);
          for (const other of actions.filter(name => name !== active)) {
            assert.ok(locked.disabled.includes(other), `${other} stays locked while submitting ${active}`);
          }
          await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pageshow')));
          assert.equal(await field('message').evaluate(input => input.readOnly), false);
          for (const name of actions) assert.equal(await action(name).isEnabled(), true);
        }
      } finally {
        await page.unroute(assistantUrl, acknowledge);
      }
    }

    await page.goto(base);
    await submit(page.getByRole('link', { name: '开始我的行程' }));
    await field('username').fill(username);
    await field('password').fill(password);
    await submit(page.getByRole('button', { name: '登录', exact: true }));
    assert.match(page.url(), /\/planning\/assistant\/$/);
    assert.equal(await page.locator('.assistant-manual, [data-assistant-form]').count(), 0);
    if (bookingViewport) {
      const send = async message => {
        await field('message').fill(message);
        await submit(action('message'));
      };
      const reply = page.locator('.assistant-bubble-reply').last();
      const card = page.getByRole('region', { name: '出游安排' });
      const generate = page.getByRole('button', { name: '确认并生成路线' });
      await send('周六想带孩子在长沙玩，帮我推荐景点。');
      await send('早上7点出发，后天晚上22点前回来，五一广场出发，预算4000');
      await send('住宿也在五一广场附近');
      assert.match(await reply.innerText(), /湖南省博物馆、湖南省地质博物馆需预约/);
      assert.equal(await card.getByText('需预约 · 尚未确认', { exact: true }).count(), 2);
      await send('全部都预约了');
      await page.reload();
      assert.match(await reply.innerText(), /请补充各自的预约日期/);
      assert.equal(await card.getByText('已预约 · 日期待确认', { exact: true }).count(), 2);
      assert.equal(await generate.count(), 0);
      await send('湖南省博物馆是28号，湖南省地质博物馆是29号。');
      assert.match(await reply.innerText(), /已确认预约/);
      assert.match(await card.innerText(), /已确认预约 · 2026-11-28/);
      assert.match(await card.innerText(), /已确认预约 · 2026-11-29/);
      await send('湖南省博物馆预约是28号10:00，其他照旧。');
      assert.match(await reply.innerText(), /具体时段未参与核算/);
      assert.match(await card.innerText(), /已确认预约 · 2026-11-29/);
      await send('把返程改到12月12日。');
      await page.getByText('请选择 2 至 14 天的跨日行程。', { exact: true }).waitFor();
      assert.match(await card.innerText(), /2026-11-28 至 2026-11-29/);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      await checkSubmissionLocks();
      await submit(generate);
      assert.match(page.url(), /\/multiday\/\d+\/$/);
      await page.getByText('湖南省博物馆', { exact: true }).first().waitFor();
      await page.getByText('湖南省地质博物馆', { exact: true }).first().waitFor();
      return;
    }
    await page.getByRole('button', { name: '安排亲子游' }).click();
    assert.match(await field('message').inputValue(), /帮我推荐景点/);
    assert.equal(await page.locator('.assistant-bubble-user').count(), 0);
    assert.equal(await page.locator('[data-assistant-transcript]').evaluate(node => getComputedStyle(node).display), 'flex');
    assert.equal(await page.locator('[data-assistant-composer]').evaluate(node => getComputedStyle(node).display), 'flex');
    if (process.env.TRAVEL_ASSISTANT_CAPTURE) {
      await page.screenshot({ path: process.env.TRAVEL_ASSISTANT_CAPTURE + '-desktop.png' });
    }
    await page.setViewportSize({ width: 390, height: 844 });

    await field('message').fill('周六出游');
    await submit(action('message'));
    const reply = page.locator('.assistant-bubble-reply').last();
    assert.match(await reply.innerText(), /出发地点、出发时间、最晚返回、单人门票预算、想去的景点/);
    assert.equal(await field('trip_date').isVisible(), false);
    assert.equal(await page.getByRole('button', { name: '确认并生成路线' }).count(), 0);
    await field('message').fill('从五一广场出发，上午9点走，晚上6点前回，预算100元，景点你推荐');
    await Promise.all([page.waitForNavigation(), field('message').press('Enter')]);
    const card = page.getByRole('region', { name: '出游安排' });
    assert.match(await card.innerText(), /2026-10-31/);
    assert.match(await card.innerText(), /五一广场附近/);
    assert.match(await card.innerText(), /09:00/);
    assert.match(await card.innerText(), /需预约 · 尚未确认/);
    assert.match(await card.innerText(), /无需预约/);
    assert.equal(await card.getByRole('list', { name: '候选景点' }).getByRole('listitem').count(), 2);
    const booking = card.getByRole('link', { name: '去官网预约' });
    assert.match(await booking.getAttribute('href'), /^https:\/\/www\.hnmsg\.net\//);
    assert.match(await booking.getAttribute('href'), /temp=card_list_18/);
    assert.equal(await booking.getAttribute('target'), '_blank');
    await page.context().route('**/*', route => new URL(route.request().url()).origin === base
      ? route.continue() : route.fulfill({ status: 200, contentType: 'text/html', body: 'Official booking test page' }));
    const [popup] = await Promise.all([page.waitForEvent('popup'), booking.click()]);
    await popup.waitForLoadState('domcontentloaded');
    await popup.close();
    assert.match(await card.innerText(), /需预约 · 尚未确认/);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    await field('message').fill('第一个推荐景点已预约');
    await submit(action('message'));
    assert.equal(await page.locator('.assistant-bubble-user').count(), 3);
    assert.equal(await page.locator('.assistant-manual, [data-assistant-form]').count(), 0);
    assert.match(await card.innerText(), /已确认预约/);
    assert.equal(await card.getByRole('link', { name: '去官网预约' }).count(), 0);
    const rightOffset = await page.locator('.assistant-bubble-user').first().evaluate(node => {
      const transcript = node.parentElement;
      const contentRight = transcript.getBoundingClientRect().left + transcript.clientLeft +
        transcript.clientWidth - parseFloat(getComputedStyle(transcript).paddingRight);
      return node.getBoundingClientRect().right - contentRight;
    });
    assert.ok(Math.abs(rightOffset) < 1, 'user bubble aligns to the right edge of the transcript');
    assert.equal(await field('trip_date').isVisible(), false);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    if (process.env.TRAVEL_ASSISTANT_CAPTURE) {
      await page.screenshot({ path: process.env.TRAVEL_ASSISTANT_CAPTURE + '-mobile.png' });
    }

    await submit(page.getByRole('button', { name: '确认并生成路线', exact: true }));
    const adopt = page.getByRole('button', { name: '使用这条路线', exact: true });
    await adopt.waitFor();
    assert.equal(await page.locator('[data-stop-code]').count(), 2);
    await submit(adopt);
    await page.getByRole('button', { name: '开始行程', exact: true }).waitFor();
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});

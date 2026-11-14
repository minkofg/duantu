const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || require.resolve('playwright', { paths: [process.cwd(), __dirname] }));
const [base, username, password, bookingViewport, mode] = process.argv.slice(2);

(async () => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless: true });
  try {
    const width = bookingViewport ? Number(bookingViewport) : 1440;
    const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 900 } });
    page.setDefaultTimeout(10000);
    const pageErrors = [];
    const consoleErrors = [];
    const failedResponses = [];
    let abortedExternal = 0;
    page.on('pageerror', error => pageErrors.push(String(error)));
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
    const assertCleanPage = async () => {
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, 'page must not overflow horizontally');
      assert.deepEqual(pageErrors, [], `unexpected pageerror: ${pageErrors.join('; ')}`);
      assert.deepEqual(consoleErrors, [], `unexpected console.error: ${consoleErrors.join('; ')}`);
      assert.deepEqual(failedResponses, [], `unexpected 4xx/5xx responses: ${failedResponses.join('; ')}`);
    };
    async function asyncSubmit(trigger) {
      const key = await page.locator('[data-assistant-composer] [name=request_key]').inputValue();
      await trigger();
      await page.waitForFunction(previous => {
        const form = document.querySelector('[data-assistant-composer]');
        return form && form.elements.request_key.value !== previous && !form.hasAttribute('aria-busy');
      }, key);
    }
    const submit = async button => {
      const partial = await button.evaluate(node => Boolean(node.closest('[data-assistant-composer], [data-assistant-card-action], [data-assistant-close-adjust]')));
      if (partial) return asyncSubmit(() => button.click());
      return Promise.all([page.waitForNavigation(), button.click()]);
    };
    const field = name => page.locator(`[name="${name}"]`);
    const action = name => page.locator(`button[data-assistant-action="${name}"]`);

    await page.goto(base);
    await submit(page.getByRole('link', { name: '开始我的行程' }));
    await field('username').fill(username);
    await field('password').fill(password);
    await submit(page.getByRole('button', { name: '登录', exact: true }));
    assert.match(page.url(), /\/planning\/assistant\/$/);
    assert.equal(await page.locator('.assistant-manual, [data-assistant-form]').count(), 0);
    if (mode === 'fallback' || mode === 'runtime-fallback') {
      if (mode === 'runtime-fallback') {
        await field('message').fill('帮我安排周六出游');
        await submit(action('message'));
      }
      const fallback = page.getByRole('region', { name: '助手暂不可用', exact: true });
      await fallback.waitFor();
      assert.match(await fallback.innerText(), /引导规划/);
      assert.match(await fallback.innerText(), /跨日规划/);
      assert.doesNotMatch(await page.locator('main').innerText(), /手动条件|手动填写条件|用本地算法规划/);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      const guided = fallback.getByRole('link', { name: '引导规划', exact: true });
      const multi = fallback.getByRole('link', { name: '跨日规划', exact: true });
      const assistantUrl = page.url();
      const guidedUrl = new URL(await guided.getAttribute('href'), base).href;
      const multiUrl = new URL(await multi.getAttribute('href'), base).href;
      await submit(guided);
      assert.equal(page.url(), guidedUrl);
      await page.goto(assistantUrl);
      if (mode === 'runtime-fallback') {
        await field('message').fill('继续安排');
        await submit(action('message'));
      }
      await submit(multi);
      assert.equal(page.url(), multiUrl);
      await assertCleanPage();
      return;
    }
    if (bookingViewport && mode === 'single-direct') {
      const send = async message => {
        await field('message').fill(message);
        await submit(action('message'));
      };
      const card = page.getByRole('region', { name: '出游安排' });
      const notice = page.locator('[data-assistant-card-notice]');
      const generate = page.getByRole('button', { name: '确认并生成路线', exact: true });

      await page.getByRole('button', { name: '安排亲子游' }).click();
      assert.match(await field('message').inputValue(), /帮我推荐景点/);
      assert.equal(await page.locator('.assistant-bubble-user').count(), 0);
      await send('周六出游');
      await send('从五一广场出发，上午9点走，晚上6点前回，预算100元，景点你推荐');
      await page.reload();
      assert.equal(await page.locator('.assistant-bubble-user').count(), 2);
      assert.equal(await card.getByRole('list', { name: '候选景点' }).getByRole('listitem').count(), 3);
      assert.match(await card.innerText(), /需预约 · 尚未确认/);
      assert.equal(await generate.count(), 0);

      // Click direct-edit toggle must-visit and verify mutual lock + PRG receipt + no fake user bubble.
      const toggleMustButton = card.getByRole('button', { name: '将湖南烈士公园设为必去', exact: true });
      await page.evaluate(() => {
        sessionStorage.removeItem('__cardLockCheck');
        const btn = document.querySelector('button[aria-label="将湖南烈士公园设为必去"]');
        btn?.closest('form')?.addEventListener('submit', () => {
          sessionStorage.setItem('__cardLockCheck', JSON.stringify({
            send: Boolean(document.querySelector('[data-assistant-composer] button[type="submit"]')?.disabled),
            reset: Boolean(document.querySelector('[data-assistant-reset] button[type="submit"]')?.disabled),
            cardButtonsDisabled: Array.from(document.querySelectorAll('.assistant-plan-card form[data-assistant-card-action] button[type="submit"]')).every(node => node.disabled),
            busy: btn.closest('form')?.getAttribute('aria-busy'),
          }));
        }, { once: true });
      });
      await submit(toggleMustButton);
      const cardLock = await page.evaluate(() => JSON.parse(sessionStorage.getItem('__cardLockCheck') || 'null'));
      assert.deepEqual(cardLock, { send: true, reset: true, cardButtonsDisabled: true, busy: 'true' },
        'direct card edits must mutually lock composer, reset, and all card action buttons');
      assert.equal(await page.locator('.assistant-bubble-user').count(), 2);
      assert.match(await notice.innerText(), /已将「湖南烈士公园」设为必去/);
      assert.equal(await card.getByRole('button', { name: '取消湖南烈士公园必去', exact: true }).count(), 1);
      await assertCleanPage();

      // Confirm single-day reservation via direct edit.
      await submit(card.getByRole('button', { name: '确认湖南美术馆已预约', exact: true }));
      assert.equal(await page.locator('.assistant-bubble-user').count(), 2);
      assert.match(await notice.innerText(), /已确认「湖南美术馆」预约（2026-10-31）/);
      assert.equal(await card.getByRole('link', { name: '去官网预约' }).count(), 0);
      assert.equal(await card.getByRole('button', { name: '取消湖南美术馆预约', exact: true }).count(), 1);
      assert.equal(await generate.count(), 1);

      // Remove third attraction via direct edit.
      await submit(card.getByRole('button', { name: '移除长沙生态动物园', exact: true }));
      assert.equal(await page.locator('.assistant-bubble-user').count(), 2);
      assert.match(await notice.innerText(), /已移除「长沙生态动物园」，并记入本次排除/);
      assert.equal(await card.getByRole('list', { name: '候选景点' }).getByRole('listitem').count(), 2);
      await page.reload();
      assert.match(await notice.innerText(), /已移除「长沙生态动物园」，并记入本次排除/);
      await assertCleanPage();

      // Next chat turn syncs latest draft facts to model and clears stale card notice.
      await send('帮我核对一下最新安排');
      assert.equal(await page.locator('.assistant-bubble-user').count(), 3);
      assert.equal(await notice.count(), 0);
      assert.match(await page.locator('.assistant-bubble-reply').last().innerText(), /最新条件已核对/);
      await assertCleanPage();

      // Generate and adopt single-day route.
      await submit(generate);
      const adopt = page.getByRole('button', { name: '使用这条路线', exact: true });
      await adopt.waitFor();
      assert.equal(await page.locator('[data-stop-code]').count(), 2);
      await submit(adopt);
      await page.getByRole('button', { name: '开始行程', exact: true }).waitFor();
      await assertCleanPage();
      return;
    }
    if (bookingViewport) {
      const send = async message => {
        await field('message').fill(message);
        await submit(action('message'));
      };
      const reply = page.locator('.assistant-bubble-reply').last();
      const card = page.getByRole('region', { name: '出游安排' });
      const notice = page.locator('[data-assistant-card-notice]');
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

      // Direct cancel of a confirmed cross-day booking: zero fake bubble, mutual lock, readiness updates.
      const bubblesBeforeCancel = await page.locator('.assistant-bubble-user').count();
      const cancelGeo = card.getByRole('button', { name: '取消湖南省地质博物馆预约', exact: true });
      await page.evaluate(() => {
        sessionStorage.removeItem('__multidayCardLock');
        const btn = document.querySelector('button[aria-label="取消湖南省地质博物馆预约"]');
        btn?.closest('form')?.addEventListener('submit', () => {
          sessionStorage.setItem('__multidayCardLock', JSON.stringify({
            send: Boolean(document.querySelector('[data-assistant-composer] button[type="submit"]')?.disabled),
            reset: Boolean(document.querySelector('[data-assistant-reset] button[type="submit"]')?.disabled),
            generate: Boolean(document.querySelector('.assistant-generate button[type="submit"]')?.disabled),
            busy: btn.closest('form')?.getAttribute('aria-busy'),
          }));
        }, { once: true });
      });
      await submit(cancelGeo);
      const multidayCardLock = await page.evaluate(() => JSON.parse(sessionStorage.getItem('__multidayCardLock') || 'null'));
      assert.deepEqual(multidayCardLock, { send: true, reset: true, generate: true, busy: 'true' });
      assert.equal(await page.locator('.assistant-bubble-user').count(), bubblesBeforeCancel);
      assert.match(await notice.innerText(), /已取消「湖南省地质博物馆」的预约确认/);
      assert.equal(await generate.count(), 0);
      await assertCleanPage();

      // Re-confirm via chat (model receives updated draft without geology booking).
      await send('湖南省地质博物馆改回29号已预约');
      assert.equal(await notice.count(), 0);
      assert.match(await card.innerText(), /已确认预约 · 2026-11-29/);
      assert.equal(await generate.count(), 1);

      await page.evaluate(() => {
        sessionStorage.removeItem('__assistantLockCheck');
        document.querySelector('[data-assistant-composer]').addEventListener('submit', () => {
          sessionStorage.setItem('__assistantLockCheck', JSON.stringify({
            send: Boolean(document.querySelector('[data-assistant-composer] button[type="submit"]')?.disabled),
            reset: Boolean(document.querySelector('[data-assistant-reset] button[type="submit"]')?.disabled),
            generate: Boolean(document.querySelector('.assistant-generate button[type="submit"]')?.disabled),
            cardButtonsDisabled: Array.from(document.querySelectorAll('.assistant-plan-card form[data-assistant-card-action] button[type="submit"]')).every(node => node.disabled),
            busy: document.querySelector('[data-assistant-composer]')?.getAttribute('aria-busy'),
          }));
        }, { once: true });
      });
      await send('帮我再核对一下');
      const lockSnapshot = await page.evaluate(() => JSON.parse(sessionStorage.getItem('__assistantLockCheck') || 'null'));
      assert.deepEqual(lockSnapshot, { send: true, reset: true, generate: true, cardButtonsDisabled: true, busy: 'true' },
        'all assistant action buttons must be mutually locked while submitting');
      assert.equal(await page.locator('.assistant-bubble-error').count(), 0);
      assert.match(await reply.innerText(), /好的，条件都已核对完毕/);
      assert.equal(await action('message').isDisabled(), false);
      assert.equal(await action('reset').isDisabled(), false);
      assert.equal(await generate.isDisabled(), false);
      await page.reload();
      assert.equal(await page.locator('.assistant-bubble-error').count(), 0);
      assert.match(await reply.innerText(), /好的，条件都已核对完毕/);
      await submit(card.getByRole('link', { name: '湖南省博物馆' }).first());
      await Promise.all([page.waitForNavigation(), page.goBack()]);
      assert.match(page.url(), /\/planning\/assistant\/$/);
      assert.equal(await page.locator('.assistant-bubble-error').count(), 0);
      assert.match(await reply.innerText(), /好的，条件都已核对完毕/);
      assert.equal(await generate.isDisabled(), false);
      await assertCleanPage();
      await submit(generate);
      assert.match(page.url(), /\/multiday\/\d+\/$/);
      await page.getByText('湖南省博物馆', { exact: true }).first().waitFor();
      await page.getByText('湖南省地质博物馆', { exact: true }).first().waitFor();
      await assertCleanPage();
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
    await asyncSubmit(() => field('message').press('Enter'));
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

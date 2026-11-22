const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || require.resolve('playwright', { paths: [process.cwd(), __dirname] }));
const [base, username, password] = process.argv.slice(2);

(async () => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(10000);
    await page.route('**/*', route => new URL(route.request().url()).origin === base
      ? route.continue() : route.abort());
    const submit = (button) => Promise.all([page.waitForNavigation(), button.click()]);
    const field = name => page.locator(`[name="${name}"]`);
    const action = name => page.locator(`button[name="action"][value="${name}"]`);

    await page.goto(base);
    await submit(page.getByRole('link', { name: '开始我的行程' }));
    await field('username').fill(username);
    await field('password').fill(password);
    await submit(page.getByRole('button', { name: '登录', exact: true }));
    assert.match(page.url(), /\/planning\/assistant\/$/);
    assert.equal(await page.locator('.assistant-manual, [data-assistant-form]').count(), 0);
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

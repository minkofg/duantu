const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || require.resolve('playwright', { paths: [process.cwd(), __dirname] }));

const [base, username, password, widthArg] = process.argv.slice(2);

(async () => {
  const width = Number(widthArg || 1440);
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless: true });
  try {
    const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 900 } });
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    await page.route('**/*', route => new URL(route.request().url()).origin === base
      ? route.continue() : route.abort());

    const checkLayout = async () => {
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, `horizontal overflow at ${width}px on ${page.url()}`);
    };
    const submit = async (locator) => {
      await Promise.all([page.waitForNavigation(), locator.click()]);
      await checkLayout();
    };
    const send = async (message) => {
      await page.locator('[name="message"]').fill(message);
      await submit(page.locator('button[name="action"][value="message"]'));
    };

    await page.goto(base + '/accounts/login/?next=/planning/assistant/');
    await page.locator('[name="username"]').fill(username);
    await page.locator('[name="password"]').fill(password);
    await submit(page.getByRole('button', { name: '登录', exact: true }));
    assert.match(page.url(), /\/planning\/assistant\/$/);

    // 1. Setup single-day plan with museum (requires reservation) and park
    await send('11月28日从五一广场出发，早上8点出发，20点返回，预算200，想去湖南省博物馆和湖南烈士公园');
    assert.equal(await page.locator('.assistant-place').count(), 0);

    // 2. Query Place A -> card visible
    await send('查一下湖南省博物馆11月28日开放时间和预约');
    assert.equal(await page.locator('.assistant-place').count(), 1);
    assert.match(await page.locator('.assistant-place').innerText(), /湖南省博物馆/);

    // 3. Non-query turn -> old card must NOT appear as current round result
    await send('预算改成300元');
    assert.equal(await page.locator('#assistant-place-title').count(), 0);
    assert.equal(await page.locator('.assistant-place').count(), 0);

    // 4. Query Place A again, then a failed turn -> error shown, old card NOT shown even after reload
    await send('再查一下湖南省博物馆');
    assert.equal(await page.locator('.assistant-place').count(), 1);
    await send('查');
    assert.equal(await page.locator('[role="alert"]').count(), 1);
    assert.equal(await page.locator('#assistant-place-title').count(), 0);
    assert.equal(await page.locator('.assistant-place').count(), 0);
    await page.reload();
    await checkLayout();
    assert.equal(await page.locator('#assistant-place-title').count(), 0);

    // 5. Confirm booking, cancel booking, re-confirm, generate, adopt, and start trip
    const card = page.getByRole('region', { name: '出游安排' });
    await send('湖南省博物馆已经预约了');
    assert.match(await card.innerText(), /已确认预约/);
    await send('取消湖南省博物馆预约');
    assert.match(await card.innerText(), /需预约 · 尚未确认/);
    await send('湖南省博物馆已经预约了');
    assert.match(await card.innerText(), /已确认预约/);

    await submit(page.getByRole('button', { name: '确认并生成路线', exact: true }));
    await submit(page.getByRole('button', { name: '使用这条路线', exact: true }));
    await submit(page.getByRole('button', { name: '开始行程', exact: true }));

    const executionUrl = page.url();
    assert.match(executionUrl, /\/execution\/trips\/\d+\/$/);
    assert.match(await page.locator('.route-summary-facts').innerText(), /2\s*处/);

    // 6. Assistant adjustment -> preview (zero side effects) -> verify execution page unchanged -> adopt
    await submit(page.getByRole('link', { name: '让助手调整', exact: true }));
    await send('跳过湖南烈士公园，预计14:30离开');
    await submit(page.getByRole('button', { name: '预览调整后的路线', exact: true }));
    const previewUrl = page.url();
    assert.match(previewUrl, /\/planning\/plan\/\d+\/result\/\?preview_id=\d+/);
    await page.getByRole('heading', { name: '调整后的路线预览' }).waitFor();
    assert.match(await page.locator('.route-summary-facts').innerText(), /1\s*处/);

    // Visiting execution detail before adopting must still show 2 stops (no side effects).
    await page.goto(executionUrl);
    await checkLayout();
    assert.match(await page.locator('.route-summary-facts').innerText(), /2\s*处/);

    // Adopt the preview and confirm the updated stop count on execution detail.
    await page.goto(previewUrl);
    await checkLayout();
    await submit(page.getByRole('button', { name: '使用这条路线', exact: true }));
    assert.match(page.url(), new RegExp(executionUrl.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));
    assert.match(await page.locator('.route-summary-facts').innerText(), /1\s*处/);

    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});

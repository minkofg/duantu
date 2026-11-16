const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || require.resolve('playwright', { paths: [process.cwd(), __dirname] }));
const [base, username, password, placeId, versionNo, routeId, durationKind, out] = process.argv.slice(2);

(async () => {
  fs.mkdirSync(out, { recursive: true });
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    await page.route('**/*', route => new URL(route.request().url()).origin === base ? route.continue() : route.abort());
    await page.goto(base + '/admin/login/');
    await page.locator('[name=username]').fill(username);
    await page.locator('[name=password]').fill(password);
    await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: '登录', exact: true }).click()]);

    async function capture(name) {
      await page.setViewportSize({ width: 1440, height: 1000 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, name + ' desktop overflow');
      await page.screenshot({ path: path.join(out, name + '-1440.png'), fullPage: true });
      await page.setViewportSize({ width: 390, height: 844 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, name + ' mobile overflow');
      if (name === 'catalog-editor') {
        const history = page.locator('.console-version-cards tr.has_original td.original').first();
        assert.ok((await history.boundingBox()).width > 200, 'History summary must not inherit Django zero-width cell');
        assert.ok((await history.locator('.console-version-meta').boundingBox()).height < 60, 'History summary must remain readable');
        assert.ok((await page.locator('.submit-row a.deletelink').boundingBox()).height >= 32, 'Delete action text must not be clipped');
      }
      await page.screenshot({ path: path.join(out, name + '-390.png'), fullPage: true });
      await page.setViewportSize({ width: 1440, height: 1000 });
    }

    await page.goto(base + '/planning/stats/?section=multiday');
    await page.getByRole('heading', { name: '跨日规划', exact: true }).waitFor();
    assert.equal(await page.locator('.console-stats-sections [aria-current=page]').innerText(), '跨日规划');
    assert.equal(await page.locator('.table-responsive table tbody tr').count(), 50);
    await Promise.all([page.waitForNavigation(), page.getByRole('link', { name: '下一页', exact: true }).click()]);
    assert.equal(await page.locator('.table-responsive table tbody tr').count(), 11);
    await page.getByLabel('记录结果', { exact: true }).selectOption('passed');
    await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: '筛选', exact: true }).click()]);
    assert.equal(await page.locator('.table-responsive table tbody tr').count(), 1);
    assert.equal(new URL(page.url()).searchParams.has('metrics_page'), false);
    await page.getByText('查看运行摘要', { exact: true }).click();
    assert.match(await page.locator('.console-mini-metrics').innerText(), /缓存命中/);
    await capture('stats-multiday');
    await page.getByRole('link', { name: 'AI 助手', exact: true }).click();
    await page.getByRole('heading', { name: '调用与费用' }).waitFor();
    await page.getByLabel('失败类型', { exact: true }).selectOption('budget');
    await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: '筛选', exact: true }).click()]);
    assert.equal(await page.locator('.table-responsive table tbody tr').count(), 50);
    assert.match(await page.locator('.table-responsive table').innerText(), /预算不足/);
    await Promise.all([page.waitForNavigation(), page.getByRole('link', { name: '下一页', exact: true }).click()]);
    assert.equal(await page.locator('.table-responsive table tbody tr').count(), 10);
    assert.equal(new URL(page.url()).searchParams.get('metric_error'), 'budget');
    await page.getByLabel('记录结果', { exact: true }).selectOption('passed');
    await page.getByLabel('失败类型', { exact: true }).selectOption('');
    await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: '筛选', exact: true }).click()]);
    assert.match(await page.locator('#content').innerText(), /¥0\.0003/);
    assert.doesNotMatch(await page.locator('#content').innerText(), /PRIVATE_BROWSER_CHAT/);
    await capture('stats-assistant');

    await page.goto(base + '/admin/catalog/place/');
    await page.getByRole('link', { name: '已超参考期', exact: true }).first().click();
    assert.match(await page.locator('#result_list').innerText(), /待核验示例景点/);
    assert.doesNotMatch(await page.locator('#result_list').innerText(), /湖南烈士公园/);
    await capture('catalog-reference-expired');
    await page.getByRole('link', { name: 'QA-ADMIN-EXPIRED', exact: true }).click();
    await page.getByRole('link', { name: '核验所属数据集', exact: true }).click();
    assert.match(await page.locator('.console-dataset-scope').innerText(), /1 个节点/);
    assert.match(await page.locator('[name=checked_at]').inputValue(), /^2020[-/]01[-/]01$/);
    await capture('dataset-recheck');

    await page.goto(base + '/admin/sharing/publicroute/');
    const reason = page.locator('input[name=reason]');
    await reason.waitFor({ state: 'visible' });
    assert.equal(await reason.getAttribute('form'), 'changelist-form');
    await reason.fill('浏览器审核：广告引流');
    await page.locator('input.action-select[value="' + routeId + '"]').check();
    const takedown = page.getByRole('button', { name: '下架所选路线', exact: true });
    assert.equal(await takedown.isEnabled(), true);
    await capture('moderation');
    await Promise.all([page.waitForNavigation(), takedown.click()]);
    assert.match(await page.locator('.messagelist').innerText(), /已下架/);

    await page.goto(base + '/admin/catalog/place/' + placeId + '/change/');
    const total = Number(await page.locator('#id_versions-TOTAL_FORMS').inputValue());
    assert.equal(await page.locator('.console-version-cards').count(), 1);
    assert.equal(await page.locator('#versions-group .console-inline-scroll').evaluate(node => node.scrollWidth > node.clientWidth + 1), false);
    const historyToggle = page.getByRole('button', { name: '查看完整资料', exact: true }).first();
    assert.equal(await historyToggle.getAttribute('aria-expanded'), 'false');
    await historyToggle.click();
    assert.equal(await page.getByRole('button', { name: '收起完整资料', exact: true }).first().getAttribute('aria-expanded'), 'true');
    await page.getByRole('button', { name: '收起完整资料', exact: true }).first().click();
    const prefix = 'id_versions-' + (total - 1) + '-';
    await page.locator('#' + prefix + 'version_no').fill(versionNo);
    await page.locator('#' + prefix + 'ticket_status').selectOption('known');
    const ticket = page.locator('#' + prefix + 'ticket_cents_human');
    await ticket.fill('40.50');
    assert.equal(await page.locator('#' + prefix + 'ticket_cents').inputValue(), '4050');
    await page.locator('#' + prefix + 'duration_status').selectOption('known');
    await page.locator('#' + prefix + 'duration_source_kind').selectOption(durationKind);
    await page.locator('#' + prefix + 'visit_duration_seconds_human').fill('90');
    assert.equal(await page.locator('#' + prefix + 'visit_duration_seconds').inputValue(), '5400');
    await page.locator('#' + prefix + 'window_status').selectOption('known');
    const windowEditor = page.locator('#' + prefix + 'open_windows').locator('xpath=following-sibling::*[1]');
    assert.equal(await page.locator('#' + prefix + 'open_windows').locator('xpath=..').locator('.console-window-editor').count(), 1);
    // Native time inputs expose different accessibility roles across Edge versions.
    await windowEditor.locator('input[type=time]').nth(0).fill('09:00');
    await windowEditor.locator('input[type=time]').nth(1).fill('17:00');
    await windowEditor.getByRole('button', { name: '添加开放时段' }).click();
    await windowEditor.locator('input[type=time]').nth(2).fill('18:00');
    await windowEditor.locator('input[type=time]').nth(3).fill('20:00');
    assert.deepEqual(JSON.parse(await page.locator('#' + prefix + 'open_windows').inputValue()), [[32400, 61200], [64800, 72000]]);
    await windowEditor.getByRole('button', { name: '移除此开放时段' }).nth(1).click();
    assert.deepEqual(JSON.parse(await page.locator('#' + prefix + 'open_windows').inputValue()), [[32400, 61200]]);
    const closureEditor = page.locator('#' + prefix + 'closure_rules').locator('xpath=following-sibling::*[1]');
    assert.equal(await page.locator('#' + prefix + 'closure_rules').locator('xpath=..').locator('.console-closure-editor').count(), 1);
    await closureEditor.getByRole('checkbox', { name: '周一', exact: true }).check();
    await closureEditor.getByLabel('其他闭馆日期').fill('2026-12-25');
    assert.deepEqual(JSON.parse(await page.locator('#' + prefix + 'closure_rules').inputValue()), {
      weekday_closed: [1], closed_dates: ['2026-12-25'],
    });
    await page.locator('#' + prefix + 'requires_reservation_status').selectOption('known');
    await page.locator('#' + prefix + 'rest_allowed_status').selectOption('known');
    // Status changes clear the submitted value, then restore the same draft.
    await page.locator('#' + prefix + 'ticket_status').selectOption('unknown');
    assert.equal(await ticket.isDisabled(), true);
    assert.equal(await page.locator('#' + prefix + 'ticket_cents').inputValue(), '');
    await page.locator('#' + prefix + 'ticket_status').selectOption('known');
    assert.equal(await page.locator('#' + prefix + 'ticket_cents').inputValue(), '4050');
    await page.locator('#versions-group .console-inline-scroll').evaluate(node => { node.scrollLeft = 0; });
    await page.locator('#versions-group .add-row a').click();
    await page.waitForFunction(previous => Number(document.querySelector('#id_versions-TOTAL_FORMS').value) > previous, total);
    assert.equal(errors.length, 0, errors.join('\n'));
    fs.writeFileSync(path.join(out, 'catalog-added-dom.html'), await page.locator('#versions-group').innerHTML());
    const addedRaw = page.locator('#versions-group tr.form-row:not(.empty-form) input[name$="-ticket_cents"]:not([name^="initial-"])').last();
    const addedPrefix = (await addedRaw.getAttribute('id')).replace(/ticket_cents$/, '');
    assert.notEqual(addedPrefix, prefix, 'Adding a row must not reuse the edited version');
    await page.locator('#' + addedPrefix + 'ticket_status').selectOption('known');
    await page.locator('#' + addedPrefix + 'ticket_cents_human').fill('12.34');
    assert.equal(await page.locator('#' + addedPrefix + 'ticket_cents').inputValue(), '1234');
    await page.locator('#' + addedPrefix + 'ticket_cents').locator('xpath=ancestor::tr[1]').locator('.inline-deletelink').click();
    assert.equal(await page.locator('#' + addedPrefix + 'ticket_cents_human').count(), 0);
    fs.writeFileSync(path.join(out, 'catalog-editor-dom.html'), await page.locator('#versions-group').innerHTML());
    await page.locator('#versions-group .console-inline-scroll').evaluate(node => { node.scrollLeft = 0; });
    await capture('catalog-editor');
    await Promise.all([page.waitForNavigation(), page.locator('input[name=_save]').click()]);
    assert.match(page.url(), /\/admin\/catalog\/place\/$/, await page.locator('#content').innerText());
    assert.equal(errors.length, 0, errors.join('\n'));
    console.log(JSON.stringify({ passed: true, screenshots: out, widths: [1440, 390] }));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

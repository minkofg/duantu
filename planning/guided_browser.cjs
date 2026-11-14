const { chromium } = require(process.env.PLAYWRIGHT_MODULE || require.resolve('playwright', { paths: [process.cwd(), __dirname] }));
const fs = require('node:fs');
const [base, user, password, out] = process.argv.slice(2);
const check = (ok, message) => { if (!ok) throw Error(message); };
(async () => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless: true });
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
    const page = await context.newPage();
    const errors = [], external = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/*', route => {
      const url = route.request().url();
      if (new URL(url).origin === new URL(base).origin) return route.continue();
      external.push(url.split('?')[0]); return route.abort();
    });
    const shot = async name => { await page.screenshot({ path: out + '/' + name + '.png', fullPage: false }); };
    const noOverflow = async () => check(!await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), 'horizontal overflow: ' + page.url());
    const choose = code => page.locator(`[name=candidate_codes][value="${code}"]`);
    const submit = async label => Promise.all([page.waitForNavigation(), page.getByRole('button', { name: label, exact: true }).click()]);
    await page.goto(base + '/accounts/login/');
    await page.locator('[name=username]').fill(user); await page.locator('[name=password]').fill(password);
    await Promise.all([page.waitForURL('**/planning/trips/'), page.locator('button[type=submit]').click()]);
    await page.goto(base + '/planning/plan/');
    check(await page.locator('[name=strategy][value=ga]').isChecked(), 'default local algorithm');
    check(!await page.locator('#rest-enabled').isChecked(), 'default rests');
    await page.locator('#guided-filter').fill('湖南美术馆');
    check(await page.locator('[data-place-card]:visible').count() === 1, 'search filter');
    await choose('CS-REAL-26').check();
    await page.locator('[name=must_visit_codes][value="CS-REAL-26"]').check();
    await page.locator('[name=reservation_codes][value="CS-REAL-26"]').check();
    await page.locator('[name=trip_date]').fill('2026-10-31');
    await page.locator('[name=trip_date]').blur();
    check(!await page.locator('[name=reservation_codes][value="CS-REAL-26"]').isChecked(), 'date change kept reservation');
    await page.locator('[name=reservation_codes][value="CS-REAL-26"]').check();
    await page.locator('#guided-filter').fill('');
    await page.locator('#guided-tag').selectOption('自然');
    check(await page.locator('[data-place-card][data-code="CS-REAL-32"]').isVisible(), 'interest filter');
    await choose('CS-REAL-32').check();
    await page.locator('#guided-filter').fill('不存在的地点');
    check(await page.locator('#picker-empty').isVisible(), 'empty result');
    check((await page.locator('#selected-count').innerText()).includes('2'), 'filter lost selection');
    await page.getByRole('button', { name: '移除湖南烈士公园', exact: true }).click();
    check(!await choose('CS-REAL-32').isChecked(), 'remove from selection');
    await page.locator('#guided-filter').fill(''); await page.locator('#guided-tag').selectOption('');
    await choose('CS-REAL-32').check();
    await page.evaluate(() => scrollTo(0, 0)); await noOverflow(); await shot('form-desktop');
    await page.setViewportSize({ width: 390, height: 844 }); await page.evaluate(() => scrollTo(0, 0));
    await noOverflow(); await shot('form-mobile');
    await page.locator('.mobile-selection').click();
    await page.locator('[name=budget_yuan]').scrollIntoViewIfNeeded(); check(!await page.locator('.mobile-selection').isVisible(), 'selection shortcut obscures settings'); await shot('requirements-mobile');
    await submit('确认要求并生成路线 →');
    check(await page.getByRole('button', { name: '使用这条路线', exact: true }).isVisible(), 'result not usable');
    check(await page.locator('.route-stop').count() === 2, 'route count');
    check(!await page.locator('[data-route-pane=map]').isVisible(), 'mobile map not collapsed');
    check(external.length === 0, 'hidden map requested an SDK');
    await page.locator('[data-route-view=map]').click();
    check(await page.locator('[data-route-pane=map]').isVisible(), 'mobile map switch');
    check(!await page.locator('[data-route-pane=route]').isVisible(), 'mobile route not hidden');
    await shot('map-mobile'); await noOverflow();

    await page.locator('[data-route-view=route]').click();
    await page.locator('[data-stop-code="CS-REAL-26"] summary').click();
    check(await page.locator('[data-stop-code="CS-REAL-26"] .stop-content').isVisible(), 'stop details');
    await shot('result-mobile');
    await page.setViewportSize({ width: 1440, height: 1000 }); await noOverflow(); await shot('result-desktop');
    if (process.env.TRAVEL_CAPTURE_LIVE_MAP === '1') {
      const live = await page.context().newPage();
      try {
        await live.goto(page.url());
        await live.locator('[data-map-panel]').scrollIntoViewIfNeeded({ timeout: 5000 });
        await live.getByText('3 段驾车路线', { exact: true }).waitFor({ timeout: 20000 });
        await live.locator('.route-map-pin').first().waitFor({ timeout: 5000 });
        await live.locator('[data-map-panel]').screenshot({ path: out + '/map-live-desktop.png' });
        console.log('Live map: rendered three road paths and numbered pins');
      } catch (error) {
        console.log('Live map preview unavailable: ' + (await live.locator('[data-map-status]').textContent({ timeout: 3000 }).catch(() => 'page unavailable')));
      } finally { await live.close(); }
    }
    // Fail once without contacting a provider; switching views must not trigger retries.
    await page.locator('[data-map-panel]').scrollIntoViewIfNeeded();
    await page.locator('[data-map-panel][data-map-state=failed]').waitFor();
    check(await page.getByRole('button', { name: '使用这条路线', exact: true }).isVisible(), 'map failure blocks route');
    // Local SDK doubles verify interaction only; they are never installed in the product.
    const installMapFixture = () => {
      window.__mapFixture = { markers: [], lines: [], centers: [], resize: 0, fit: 0, maps: 0 };
      window.AMap = {
        LngLat: function (lng, lat) { this.lng = lng; this.lat = lat; },
        convertFrom: (items, type, callback) => callback('error', { info: 'DAILY_LIMIT_REACHED' }),
        Marker: function (options) {
          this.options = options; this.callbacks = {}; window.__mapFixture.markers.push(this);
          this.setMap = map => { this.map = map; }; this.setzIndex = () => {}; this.setLabel = () => {};
          this.setPosition = position => { options.position = position; };
          this.getPosition = () => options.position; this.getTitle = () => options.title;
          this.on = (name, cb) => { this.callbacks[name] = cb; };
        },
        Polyline: function (options) {
          this.options = options; this.callbacks = {};
          this.setMap = map => { this.map = map; };
          this.on = (name, cb) => { this.callbacks[name] = cb; };
          window.__mapFixture.lines.push(this);
        },
        Map: function () {
          window.__mapFixture.maps++;
          this.on = (name, cb) => { if (name === 'complete') setTimeout(cb, 20); };
          this.setCenter = position => window.__mapFixture.centers.push(position);
          this.setFitView = () => { window.__mapFixture.fit++; };
          this.resize = () => { window.__mapFixture.resize++; };
        }
      };
    };
    await page.evaluate(installMapFixture);
    await page.locator('[data-map-retry]').click();
    await page.getByText('3 段驾车路线', { exact: true }).waitFor({ timeout: 5000 });
    const drawing = await page.evaluate(() => ({
      paths: window.__mapFixture.lines.map(line => line.options.path.length),
      pins: window.__mapFixture.markers.map(marker => marker.options.content.textContent),
      fit: window.__mapFixture.fit
    }));
    check(drawing.paths.length === 3 && drawing.paths.every(size => size > 2), 'road shapes not drawn');
    check(drawing.pins.join(',') === '起,1,2', 'route markers not numbered');
    check(drawing.fit === 1, 'initial map view not fitted');
    await page.evaluate(() => window.__mapFixture.lines[2].callbacks.click());
    check((await page.locator('[data-map-status]').innerText()).includes('→ 五一广场附近 ·'), 'road line detail');
    await page.locator('[data-map-fit]').click();
    check(await page.evaluate(() => window.__mapFixture.fit === 2), 'reset route view');
    await page.locator('[data-stop-code="CS-REAL-26"] [data-map-target]').click();
    check(await page.evaluate(() => window.__mapFixture.centers.length > 0), 'route to map link');
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator('[data-route-view=map]').click();
    check(await page.evaluate(() => window.__mapFixture.resize > 0), 'map not resized');
    await page.evaluate(() => window.__mapFixture.markers[1].callbacks.click());
    check(await page.locator('[data-route-pane=route]').isVisible(), 'marker to route link');
    await submit('使用这条路线');
    check(await page.getByText('路线已保存', { exact: true }).isVisible(), 'adoption');
    check(await page.getByText('为你推荐的路线', { exact: true }).isVisible(), 'adopted result missing');
    const map = JSON.parse(await page.locator('#map-panel-data').textContent());
    check(map.points.length === 3, 'map differs from displayed route');
    await submit('开始行程');
    const executionUrl = page.url();
    await page.setViewportSize({ width: 1440, height: 1000 }); await shot('execution-desktop');
    check(!await page.locator('[name=payment_yuan]').first().isVisible(), 'payment visible');
    check(!await page.getByRole('button', { name: '游览完成', exact: true }).isVisible(), 'record is required');
    await page.goto(base + '/planning/trips/'); await page.locator('.journey-cover img').first().evaluate(img => img.decode()); await noOverflow(); await shot('trips-desktop');
    await page.setViewportSize({ width: 390, height: 844 }); await shot('trips-mobile');
    await Promise.all([page.waitForNavigation({ waitUntil: 'load' }), page.locator('.journey-card').first().click()]);
    check(page.url() === executionUrl, 'card route');
    await noOverflow(); await shot('execution-mobile');
    const navigation = new URL(await page.locator('[data-stop-code="CS-REAL-26"] .stop-navigation').getAttribute('href'));
    check((await page.locator('[data-stop-code="CS-REAL-26"] .stop-navigation').innerText()).includes('高德导航'), 'navigation label');
    check(navigation.origin + navigation.pathname === 'https://uri.amap.com/navigation', 'navigation target');
    check(navigation.searchParams.get('callnative') === '1', 'navigation app link');
    const firstStop = map.points.find(point => point.code === 'CS-REAL-26');
    check(navigation.searchParams.get('to') === [firstStop.display_longitude, firstStop.display_latitude, firstStop.name].join(','), 'navigation coordinates');
    await context.grantPermissions(['geolocation']);
    await context.setGeolocation({longitude: firstStop.longitude, latitude: firstStop.latitude, accuracy: 10});
    await page.evaluate(installMapFixture);
    await page.locator('[data-route-view=map]').click();
    await page.locator('[data-route-pane=map]').waitFor({ state: 'visible', timeout: 5000 });
    await page.locator('[data-map-panel]').scrollIntoViewIfNeeded();
    await page.locator('[data-map-location]').waitFor({timeout:5000});
    check(await page.evaluate(() => window.__mapFixture.markers.length === 3), 'location was enabled before click');
    await page.locator('[data-map-location]').click();
    await page.waitForFunction(() => window.__mapFixture.markers.length === 4, null, {timeout:5000});
    const dotPosition = () => page.evaluate(() => window.__mapFixture.markers[3].getPosition());
    const firstPosition = await dotPosition();
    check(Math.abs(firstPosition[0] - firstStop.display_longitude) < 0.000001 &&
          Math.abs(firstPosition[1] - firstStop.display_latitude) < 0.000001, 'location projection differs from route markers');
    await context.setGeolocation({longitude: firstStop.longitude + 0.005, latitude: firstStop.latitude, accuracy: 10});
    await page.waitForFunction(lng => window.__mapFixture.markers[3].getPosition()[0] > lng + 0.004, firstPosition[0], {timeout:5000});
    await page.locator('[data-map-fit]').click();
    await page.locator('[data-map-recenter]').click();
    await page.locator('[data-map-location]').click();
    check(await page.evaluate(() => window.__mapFixture.markers[3].map === null), 'stopping location left a live marker');
    await noOverflow();
    await page.locator('[data-route-view=route]').click();
    await page.locator('[data-stop-code="CS-REAL-32"] [data-trip-action=skip]').click();
    check(await page.locator('#adjust-dialog').isVisible(), 'skip dialog');
    check(await page.locator('[name=skip_codes][value="CS-REAL-32"]').isChecked(), 'skip not preselected');
    check(await page.locator('[name=skip_codes][value="CS-REAL-26"]').isDisabled(), 'must visit skippable');
    await page.locator('#adjust-dialog .action-time > summary').click();
    await page.locator('#adjust-time').fill('09:30:00'); await shot('adjust-mobile');
    await submit('预览调整后的路线');
    check(await page.getByText('调整后的路线预览', { exact: true }).isVisible(), 'adjustment preview');
    await Promise.all([page.waitForNavigation({ waitUntil: 'load' }), page.getByRole('link', { name: '查看当天路线', exact: true }).click()]);
    check(await page.locator('.day-stop').count() === 2, 'preview overwrote adopted route');
    await page.locator('[data-stop-code="CS-REAL-26"] [data-trip-action=time]').click();
    check(await page.locator('#adjust-dialog').isVisible(), 'time dialog');
    await page.locator('[aria-label="关闭路线调整"]').click();
    check(await page.locator('[data-trip-action=record]').count() === 0, 'card record button still rendered');
    check(await page.locator('[data-stop-code="CS-REAL-26"] a[href$="#place-reviews"]').count() === 1, 'place review link missing');
    await Promise.all([
      page.waitForNavigation(),
      page.locator('[data-stop-code="CS-REAL-26"] a[href$="#place-reviews"]').click(),
    ]);
    check(page.url().endsWith('#place-reviews') && await page.locator('#place-reviews').isVisible(), 'place reviews anchor did not open');
    await Promise.all([page.waitForNavigation(), page.goBack()]);
    await page.locator('[data-dialog-open="record-dialog"]').click();
    check(await page.locator('#record-place').inputValue() === 'CS-REAL-26', 'wrong record target');
    await submit('游览完成');
    check(await page.getByText('✓ 已确认完成', { exact: true }).isVisible(), 'direct completion');
    check(await page.locator('[data-stop-code="CS-REAL-26"] .stop-navigation').count() === 0, 'navigation remains on completed stop');
    const completedStop = page.locator('[data-stop-code="CS-REAL-26"]');
    await completedStop.locator('.stop-detail > summary').click();
    await completedStop.getByText('记录门票', { exact: true }).click();
    await completedStop.getByLabel('已付门票（元）').fill('0');
    await submit('保存门票');
    await page.locator('#trip-records > summary').click();
    check(await page.locator('#trip-records').getByText('0.00 元', { exact: true }).isVisible(), 'payment missing from trip records');
    await page.locator('[data-stop-code="CS-REAL-32"] [data-trip-action=skip]').click();
    await submit('预览调整后的路线');
    await shot('adjustment-preview-mobile'); await submit('使用这条路线');
    check(await page.locator('.day-stop').count() === 0, 'return route not adopted');
    check(await page.getByRole('button', { name: '更多 ···', exact: true }).count() === 0, 'old actions menu still visible');
    await page.getByRole('button', { name: '结束行程', exact: true }).click();
    const finishDialog = page.getByRole('dialog', { name: '确认结束行程？' });
    await finishDialog.getByRole('button', { name: '取消', exact: true }).click();
    check(await page.getByRole('button', { name: '结束行程', exact: true }).isVisible(), 'cancel ended the trip');
    await page.getByRole('button', { name: '结束行程', exact: true }).click();
    await submit('确认结束');
    check(await page.getByRole('button', { name: '结束行程', exact: true }).count() === 0, 'finish button remains after ending');
    await noOverflow();
    await page.goto(base + '/planning/trips/');
    check(await page.getByRole('link', { name: '已归档', exact: true }).count() === 0, 'archive tab still visible');
    check(await page.locator('.journey-item').count() === 1, 'finished trip missing from the list');
    check(await page.getByRole('button', { name: '删除行程', exact: true }).count() === 1, 'finished trip has no delete control');

    const csrfToken = await page.locator('input[name=csrfmiddlewaretoken]').first().inputValue();
    const draft = await page.request.post(base + '/planning/trips/new/', {
      form: { name: '待删除测试行程', trip_date: '2026-10-31', csrfmiddlewaretoken: csrfToken },
      maxRedirects: 0
    });
    check(draft.status() === 302, 'test draft not created');
    await page.reload();
    const draftCard = page.locator('.journey-item').filter({ hasText: '待删除测试行程' });
    await draftCard.getByRole('button', { name: '删除行程', exact: true }).click();
    const deleteDialog = page.getByRole('dialog', { name: '删除这份行程？' });
    await deleteDialog.getByRole('button', { name: '取消', exact: true }).click();
    check(await draftCard.isVisible(), 'cancel removed the draft');
    await draftCard.getByRole('button', { name: '删除行程', exact: true }).click();
    await submit('确认删除');
    check(await draftCard.count() === 0, 'confirmed draft deletion failed');
    check(await page.locator('.journey-item').count() === 1, 'deletion affected another trip');

    await page.goto(base + '/planning/stats/'); await page.locator('[name=strategy]').selectOption('ga'); await submit('筛选');
    check(await page.getByText('通过路线的质量与耗时', { exact: true }).isVisible(), 'stats');
    await page.goto(base + '/planning/stats/validation/');
    await Promise.all([
      page.waitForURL('**/planning/stats/validation/realdata-formal-20261102T203912-069b98/'),
      page.locator('a[href$="/realdata-formal-20261102T203912-069b98/"]').click(),
    ]);
    const historicalRows = [];
    const historicalSummary = await page.locator('.task-comparison').innerText();
    let historicalPages = 0;
    while (true) {
      const current = await page.locator('table.console-pair-table tbody tr[data-pair]').evaluateAll(rows => rows.map(row => ({
        pair: row.dataset.pair, group: row.cells[1].textContent.trim(),
      })));
      check(current.length > 0 && current.length <= 20, 'invalid paired page size');
      for (let index = 0; index < current.length; index += 2) {
        check(current[index]?.pair === current[index + 1]?.pair, 'A/B pair was split across pages');
      }
      check(await page.locator('.task-comparison').innerText() === historicalSummary, 'pagination changed full-filter comparison');
      historicalRows.push(...current); historicalPages++;
      const next = page.getByRole('navigation', {name: '实验配对分页'}).getByRole('link', {name: '下一页', exact: true});
      if (!await next.count()) break;
      await Promise.all([page.waitForNavigation(), next.click()]);
    }
    const rowCount = historicalRows.length;
    check(rowCount === 200, 'historical rows: expected 200, got ' + rowCount + ' at ' + page.url());
    check(new Set(historicalRows.map(row => row.pair + '|' + row.group)).size === 200, 'historical rows duplicated across pages');
    check(historicalPages === 10, 'historical paired pagination did not expose every page');

    await page.goto(base + '/share/');
    await page.locator('article').filter({hasText: '长沙博物馆与公园一日游'}).getByRole('link', {name: '查看路线'}).click();
    await submit('复制并规划');
    const plannedNames = ['湖南省博物馆', '湖南烈士公园', '长沙博物馆'];
    check((await page.locator('#selected-place-list li span').allTextContents()).join(',') === plannedNames.join(','), 'copy lost original stops or order');
    await page.locator('#trip-date').fill('2026-11-07');
    await page.locator('#trip-deadline').fill('19:00');
    await submit('帮我重新排序');
    check(await page.getByText('已安排 1 处，2 处未安排', {exact: true}).isVisible(), 'missing stops were not explained');
    check(await page.getByText('尚未确认预约', {exact: false}).count() === 2, 'reservation reason missing');
    await page.locator('a[href$="#reservation-CS-REAL-04"]').click();
    await page.waitForFunction(() => document.activeElement.id === 'reservation-CS-REAL-04');
    check(await page.locator('#trip-date').inputValue() === '2026-11-07', 'correcting reservation lost date');
    await page.locator('#reservation-CS-REAL-04').check();
    await submit('按原顺序核算');
    check(await page.getByRole('button', {name: '使用这条路线', exact: true}).count() === 0, 'failed exact route can be adopted');
    await page.locator('a[href$="#reservation-CS-REAL-21"]').click();
    await page.locator('#reservation-CS-REAL-21').check();
    await submit('按原顺序核算');
    check((await page.locator('.route-stop .stop-summary > strong').allTextContents()).join(',') === plannedNames.join(','), 'exact preview changed the stop order');
    await submit('使用这条路线');
    const resultMapUrl = page.url();
    await page.getByRole('link', {name: '分享路线', exact: true}).click();
    await page.locator('#cf-fields').check();
    await page.locator('#cf-review').check();
    await submit('确认发布');
    const publishedLink = await page.locator('[data-public-link]').inputValue();
    check(publishedLink.includes('/share/routes/'), 'public URL missing after publishing');
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    await page.getByRole('button', {name: '复制链接', exact: true}).click();
    await page.getByText('链接已复制。', {exact: true}).waitFor({timeout:5000});
    check(await page.evaluate(() => navigator.clipboard.readText()) === publishedLink, 'clipboard differs from the public URL');
    await page.getByRole('link', {name: '查看公开路线', exact: true}).click();
    check(page.url() === publishedLink, 'publish page link opened the wrong route');
    await noOverflow();

    const tripId = new URL(executionUrl).pathname.match(/trips\/(\d+)/)[1];
    const mapEntries = {
      place: base + '/catalog/place/CS-REAL-26/',
      public: publishedLink,
      result: resultMapUrl,
      trip: base + '/planning/trips/' + tripId + '/',
      execution: executionUrl
    };
    for (const width of [1440, 390]) {
      const mapPage = await context.newPage();
      await mapPage.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
      let sdkRequests = 0;
      mapPage.on('pageerror', error => errors.push(error.message));
      await mapPage.addInitScript(() => {
        window.__locationRequests = 0;
        navigator.geolocation.getCurrentPosition = navigator.geolocation.watchPosition = () => ++window.__locationRequests;
      });
      await mapPage.route('**/*', route => {
        const url = new URL(route.request().url());
        if (url.origin === base) return route.continue();
        if (url.hostname !== 'webapi.amap.com') return route.abort();
        sdkRequests++;
        return route.fulfill({contentType:'application/javascript', body:'(' + installMapFixture.toString() + ')();'});
      });
      for (const [entry, url] of Object.entries(mapEntries)) {
        const initialRequests = sdkRequests;
        const response = await mapPage.goto(url);
        check(response.ok(), entry + ' HTTP ' + response.status());
        const panel = mapPage.locator('[data-map-panel]');
        const tab = mapPage.locator('[data-route-view=map]:visible');
        if (await tab.count() && !await panel.isVisible()) {
          check(sdkRequests === initialRequests, entry + ' loaded in hidden tab');
          await tab.click();
        }
        await panel.scrollIntoViewIfNeeded();
        await panel.locator('[data-map-canvas]:visible').waitFor();
        await panel.locator('[data-map-refresh]:visible').waitFor();
        check(sdkRequests === initialRequests + 1, entry + ' SDK request count');
        check(await mapPage.evaluate(() => window.__locationRequests === 0), entry + ' requested location');
        const toolbar = panel.locator('.map-panel-toolbar');
        const picker = toolbar.locator('select');
        await picker.focus();
        await mapPage.keyboard.press('Shift+Tab');
        await mapPage.keyboard.press('Tab');
        check(await picker.evaluate(el => el.matches(':focus-visible') && getComputedStyle(el).outlineWidth === '2px'), entry + ' keyboard focus');
        check(await toolbar.evaluate(el => {
          const outer = el.getBoundingClientRect();
          const title = el.querySelector('h2').getBoundingClientRect();
          const picker = el.querySelector('select').getBoundingClientRect();
          return title.right <= picker.left && picker.right <= outer.right + 1 && outer.right <= innerWidth;
        }), entry + ' toolbar alignment at ' + width);
        await mapPage.evaluate(() => scrollTo(0,0));
        await panel.scrollIntoViewIfNeeded();
        check(await mapPage.evaluate(() => window.__mapFixture.maps === 1), entry + ' initialized twice');
        await panel.screenshot({path: out + '/map-' + entry + '-' + width + '.png'});
      }
      await mapPage.close();
    }

    check(!errors.length, errors.join(';'));
    const result = { passed: true, desktopAndMobile: true, mapEntries: Object.keys(mapEntries), noPageErrors: true, batchRows: 200, defaultLocalAlgorithm: true, defaultRestOff: true, selectionFilters: true, mapSwitchAndLinkedMarkers: 'local SDK fixture', mapFailureKeepsRouteUsable: true, directCardActions: true };
    fs.writeFileSync(out + '/browser-result.json', JSON.stringify(result, null, 2)); console.log(JSON.stringify(result));
  } finally { await browser.close(); }
})().catch(error => { console.error(error.stack); process.exitCode = 1; });

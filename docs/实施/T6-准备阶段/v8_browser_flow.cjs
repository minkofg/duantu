const fs = require('node:fs');
const assert = require('node:assert/strict');

const [base, username, password, outputDir, routeCsv, originCode, interest, tripDate, reservationCsv] = process.argv.slice(2);
if (!base || !username || !password || !outputDir || !routeCsv || !originCode || !interest || !tripDate) {
  throw new Error('usage: node v7_1_browser_flow.cjs BASE USER PASS OUTPUT ROUTE ORIGIN INTEREST DATE [RESERVATION_CODES]');
}
// The approved runtime can write in the project workspace but its default Windows
// TEMP location is restricted; keep Playwright's ephemeral profile in this test stage.
process.env.TEMP = outputDir;
process.env.TMP = outputDir;
process.env.TMPDIR = outputDir;
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || require.resolve('playwright', { paths: [process.cwd(), __dirname] }));

const route = routeCsv.split(',').filter(Boolean);
const reservationCodes = (reservationCsv || routeCsv).split(',').filter(Boolean);
const output = outputDir;
fs.mkdirSync(output, { recursive: true });
const evidence = {
  date: tripDate, route, explicitReservationCodes: reservationCodes, steps: [],
  pageErrors: [], http500: [], externalBlocked: [], screenshots: [],
  mapPayloadVerified: false, mapPointCount: 0, executionStarted: false,
};
let browser;
let page;

const record = (step) => evidence.steps.push(step);
const screenshot = async (name, fullPage = false) => {
  const target = `${output}/${name}`;
  await page.screenshot({ path: target, fullPage });
  evidence.screenshots.push(target);
};
const submit = async (form) => {
  await form.locator('button[type=submit]').first().click();
  await page.waitForLoadState('networkidle');
};
const openContaining = async (locator) => {
  await locator.evaluate((element) => {
    for (let parent = element.parentElement; parent; parent = parent.parentElement) {
      if (parent.tagName === 'DETAILS') parent.open = true;
    }
  });
};

(async () => {
  try {
    browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless: true, timeout: 15000 });
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
    await context.route('**/*', (route) => {
      const url = route.request().url();
      const hostname = new URL(url).hostname.toLowerCase();
      const amapHost = hostname === 'amap.com' || hostname.endsWith('.amap.com') ||
        hostname === 'autonavi.com' || hostname.endsWith('.autonavi.com');
      if (url.startsWith(`${base}/`) || amapHost) return route.continue();
      evidence.externalBlocked.push(hostname);
      return route.abort();
    });
    page = await context.newPage();
    page.on('pageerror', (error) => evidence.pageErrors.push(String(error.message).replace(/([?&](?:key|jscode)=)[^&\s]+/gi, '$1[redacted]')));
    page.on('response', (response) => {
      if (response.status() >= 500) evidence.http500.push({ path: new URL(response.url()).pathname, status: response.status() });
    });

    await page.goto(`${base}/accounts/login/`);
    await page.locator('[name=username]').fill(username);
    await page.locator('[name=password]').fill(password);
    await submit(page.locator('form').filter({ has: page.locator('[name=username]') }));
    record('test user logged in through the real login form');
    await screenshot('v8-browser-login.png');

    await page.goto(`${base}/planning/candidates/`);
    for (const code of route) {
      const add = page.locator('form')
        .filter({ has: page.locator(`[name=place_code][value="${code}"]`) })
        .filter({ has: page.locator('[name=action][value=add]') });
      await submit(add);
    }
    record('saved real places in the personal collection');
    await screenshot('v8-browser-candidates.png');

    const tripUrl = await require('./create-current-trip.cjs')(page, {
      base, tripDate, route, originCode, interest, reservations: reservationCodes,
    });

    const conditions = page.locator('form[action$="/conditions/review/"]');
    await openContaining(conditions);
    await conditions.locator('[name=origin_code]').selectOption(originCode);
    await conditions.locator('[name=depart]').fill('09:00:00');
    await conditions.locator('[name=deadline]').fill('18:00:00');
    await conditions.locator('[name=budget_yuan]').fill('100.00');
    for (const code of route) {
      await conditions.locator(`[name=candidate_codes][value="${code}"]`).check();
      await conditions.locator(`[name=must_visit_codes][value="${code}"]`).check();
    }
    const restStarts = await conditions.locator('[name=rest_start]').all();
    const restEnds = await conditions.locator('[name=rest_end]').all();
    for (let index = 0; index < restStarts.length; index += 1) {
      await restStarts[index].fill(index === 0 ? '09:00:00' : '');
      await restEnds[index].fill(index === 0 ? '09:30:00' : '');
    }
    for (const tag of await conditions.locator('[name=interest_tags]').all()) await tag.uncheck();
    await conditions.getByLabel(interest, { exact: true }).check();
    await conditions.locator(`[name=rest_node_codes][value="${originCode}"]`).check();
    for (const code of reservationCodes) await conditions.locator(`[name=reservation_codes][value="${code}"]`).check();
    await submit(conditions);
    record('reviewed date-bound conditions with interest, origin rest, and explicit user reservation statements');
    await screenshot('v8-browser-condition-review.png');

    const confirm = page.locator('form').filter({ has: page.getByRole('button', { name: '确认并生成新条件版本', exact: true }) });
    await submit(confirm);
    assert.equal(page.url(), tripUrl, 'condition confirmation did not return to the workbench');
    record('confirmed the reviewed condition version');
    await screenshot('v8-browser-condition-confirmed.png');

    const draft = page.locator('form[action$="/draft/"]');
    await openContaining(draft);
    const orderSlots = draft.locator('select[name=order]');
    assert((await orderSlots.count()) >= route.length, 'manual order slots missing');
    for (let index = 0; index < route.length; index += 1) await orderSlots.nth(index).selectOption(route[index]);
    await submit(draft);
    record('saved the manual route order through visible workbench controls');

    const manualForm = page.locator('form[action$="/preview/"]');
    await openContaining(manualForm);
    await submit(manualForm);
    const manualText = await page.locator('main').innerText();
    record('completed manual route calculation and preview');
    await screenshot('v8-browser-manual-preview.png');

    await page.goto(tripUrl);
    await page.waitForLoadState('networkidle');
    record('returned from the manual preview comparison to the workbench');

    const ga = page.locator('form[action$="/ga-search/"]');
    await openContaining(ga);
    await ga.locator('details').evaluate((details) => { details.open = true; });
    const settings = {
      population: '8', elites: '2', tournament_size: '3', crossover_rate: '0.8',
      mutation_rate: '0.2', max_generations: '4', max_submissions: '40',
      wall_clock_limit_seconds: '5', seed: '20261031',
    };
    for (const [name, value] of Object.entries(settings)) {
      const input = ga.locator(`[name="${name}"]`);
      if (await input.count()) await input.fill(value);
    }
    await submit(ga);
    assert.match(new URL(page.url()).pathname, /\/ga-runs\/\d+\/$/, 'pure GA did not reach the actual run result page');
    const gaText = await page.locator('main').innerText();
    record('pure GA completed and displayed its production run result page');
    await screenshot('v8-browser-ga-result.png');

    await page.getByRole('link', { name: '进入比较与采用', exact: true }).click();
    await page.waitForLoadState('networkidle');
    await screenshot('v8-browser-compare.png');
    await page.getByRole('button', { name: '确认采用该预览', exact: true }).click();
    await page.waitForLoadState('networkidle');
    const adoptedText = await page.locator('main').innerText();
    record('confirmed adoption through the comparison page');
    await screenshot('v8-browser-adopted.png');

    const mapPanel = page.locator('[data-map-panel]');
    evidence.mapPanelStateBeforeLoad = await mapPanel.getAttribute('data-map-state');
    evidence.mapCanvasHiddenBeforeLoad = await mapPanel.locator('[data-map-canvas]').isHidden();
    evidence.manualLoadingAvailable = await mapPanel.getByRole('button', { name: '加载地图', exact: true }).isEnabled();
    assert(evidence.mapCanvasHiddenBeforeLoad, 'map canvas should remain hidden before a manual click');
    assert(evidence.manualLoadingAvailable, 'manual map loading is not configured');
    const mapPayload = await page.locator('#map-panel-data').evaluate((node) => JSON.parse(node.textContent || 'null'));
    assert(mapPayload && Array.isArray(mapPayload.points), 'real map payload is missing');
    const parkPoint = mapPayload.points.find((point) => point.code === 'CS-REAL-32');
    const artPoint = mapPayload.points.find((point) => point.code === 'CS-REAL-26');
    assert(parkPoint && artPoint, 'real route stops are absent from the map payload');
    assert.equal(parkPoint.coordinate_system, 'WGS84');
    assert.equal(parkPoint.longitude, 112.995);
    assert.equal(parkPoint.latitude, 28.2180555556);
    assert.equal(parkPoint.entrance_verified, false);
    evidence.mapPayloadVerified = true;
    evidence.mapPointCount = mapPayload.points.length;
    evidence.mapUnlocatableCount = mapPayload.unlocatable.length;
    evidence.mapPointCodes = mapPayload.points.map((point) => point.code);
    evidence.mapCoordinateSystems = [...new Set(mapPayload.points.map((point) => point.coordinate_system))];
    evidence.mapStateBeforeUserLoad = await mapPanel.getAttribute('data-map-state');
    await openContaining(mapPanel.locator('[data-map-sources]'));
    evidence.mapAttributionText = await mapPanel.locator('[data-map-sources]').innerText();
    assert.match(evidence.mapAttributionText, /Wikidata/);
    assert.match(evidence.mapAttributionText, /OpenStreetMap/);
    record('verified the real WGS84 map payload, source links and unverified entrance role without auto-loading the SDK');
    await screenshot('v8-browser-map-payload.png');

    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => window.scrollTo(0, 0));
    await screenshot('v8-browser-mobile-workbench.png');
    await page.locator('#map').scrollIntoViewIfNeeded();
    await screenshot('v8-browser-mobile-map.png');
    record('captured a phone-width workbench and map view');

    const startExecution = page.getByRole('button', { name: '开始执行', exact: true });
    assert(await startExecution.isEnabled(), 'adopted real plan is not startable');
    await startExecution.click();
    await page.waitForLoadState('networkidle');
    assert.match(new URL(page.url()).pathname, /\/execution\//, 'start execution did not reach execution UI');
    evidence.executionStarted = true;
    evidence.executionTextTail = (await page.locator('main').innerText()).slice(-1000);
    record('started the adopted plan through the real execution entry in the isolated test database');
    await screenshot('v8-browser-execution-mobile.png');

    evidence.tripUrl = tripUrl;
    evidence.currentUrl = page.url();
    evidence.manualTextTail = manualText.slice(-1200);
    evidence.gaTextTail = gaText.slice(-1200);
    evidence.adoptedTextTail = adoptedText.slice(-1200);
    assert.equal(evidence.pageErrors.length, 0, 'browser page errors');
    assert.equal(evidence.http500.length, 0, 'HTTP 500 responses');
    assert.equal(evidence.externalBlocked.length, 0, 'unexpected external network requests');
    evidence.passed = true;
  } catch (error) {
    evidence.passed = false;
    evidence.error = String(error.message).replace(/([?&](?:key|jscode)=)[^&\s]+/gi, '$1[redacted]');
    evidence.failureUrl = page ? page.url() : null;
    if (page) {
      try { await screenshot('v8-browser-failure.png'); } catch (_) {}
    }
    process.exitCode = 1;
    console.error(evidence.error);
  } finally {
    if (browser) await browser.close();
    fs.writeFileSync(`${output}/v8-browser-summary.json`, JSON.stringify(evidence, null, 2));
    console.log(JSON.stringify(evidence));
  }
})();

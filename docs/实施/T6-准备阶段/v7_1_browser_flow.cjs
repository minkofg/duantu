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
const evidence = { date: tripDate, route, explicitReservationCodes: reservationCodes, steps: [], pageErrors: [], http500: [], externalBlocked: [], screenshots: [] };
let browser;
let page;

const record = (step) => evidence.steps.push(step);
const screenshot = async (name) => {
  const target = `${output}/${name}`;
  await page.screenshot({ path: target, fullPage: false });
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
    await context.route('**/*', (request) => {
      if (request.request().url().startsWith(`${base}/`)) return request.continue();
      evidence.externalBlocked.push(new URL(request.request().url()).hostname);
      return request.abort();
    });
    page = await context.newPage();
    page.on('pageerror', (error) => evidence.pageErrors.push(error.message));
    page.on('response', (response) => {
      if (response.status() >= 500) evidence.http500.push({ path: new URL(response.url()).pathname, status: response.status() });
    });

    await page.goto(`${base}/accounts/login/`);
    await page.locator('[name=username]').fill(username);
    await page.locator('[name=password]').fill(password);
    await submit(page.locator('form').filter({ has: page.locator('[name=username]') }));
    record('test user logged in through the real login form');
    await screenshot('v7.1-browser-login.png');

    await page.goto(`${base}/planning/candidates/`);
    for (const code of route) {
      const add = page.locator('form')
        .filter({ has: page.locator(`[name=place_code][value="${code}"]`) })
        .filter({ has: page.locator('[name=action][value=add]') });
      await submit(add);
    }
    record('saved real places in the personal collection');
    await screenshot('v7.1-browser-candidates.png');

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
    await screenshot('v7.1-browser-condition-review.png');

    const confirm = page.locator('form').filter({ has: page.getByRole('button', { name: '确认并生成新条件版本', exact: true }) });
    await submit(confirm);
    assert.equal(page.url(), tripUrl, 'condition confirmation did not return to the workbench');
    record('confirmed the reviewed condition version');
    await screenshot('v7.1-browser-condition-confirmed.png');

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
    await screenshot('v7.1-browser-manual-preview.png');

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
    await screenshot('v7.1-browser-ga-result.png');

    await page.getByRole('link', { name: '进入比较与采用', exact: true }).click();
    await page.waitForLoadState('networkidle');
    await screenshot('v7.1-browser-compare.png');
    await page.getByRole('button', { name: '确认采用该预览', exact: true }).click();
    await page.waitForLoadState('networkidle');
    const adoptedText = await page.locator('main').innerText();
    record('confirmed adoption through the comparison page');
    await screenshot('v7.1-browser-adopted.png');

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
    evidence.error = error.message;
    evidence.failureUrl = page ? page.url() : null;
    if (page) {
      try { await screenshot('v7.1-browser-failure.png'); } catch (_) {}
    }
    process.exitCode = 1;
    console.error(error.stack || error);
  } finally {
    if (browser) await browser.close();
    fs.writeFileSync(`${output}/v7.1-browser-summary.json`, JSON.stringify(evidence, null, 2));
    console.log(JSON.stringify(evidence));
  }
})();

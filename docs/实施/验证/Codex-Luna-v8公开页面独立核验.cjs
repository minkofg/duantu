const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const { chromium } = require('C:/Users/JG/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const output = 'D:/ai/gpt-code/毕业设计/docs/实施/证据/Codex-Luna-v8-独立公开页面';
fs.mkdirSync(output, { recursive: true });
(async () => {
  const browser = await chromium.launch({ channel: 'msedge', headless: true, timeout: 15000 });
  const summary = { pages: [], externalRequestCountBeforeManualLoad: 0, pageErrorCount: 0 };
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.hostname !== '127.0.0.1') {
        summary.externalRequestCountBeforeManualLoad++;
        return route.abort();
      }
      assert.equal(route.request().method(), 'GET');
      return route.continue();
    });
    const page = await context.newPage();
    page.on('pageerror', () => summary.pageErrorCount++);
    for (const [name, url] of [['home', '/'], ['guide', '/guide/'], ['catalog', '/catalog/'], ['park', '/catalog/place/CS-REAL-32/']]) {
      const response = await page.goto('http://127.0.0.1:8000' + url, { waitUntil: 'networkidle', timeout: 20000 });
      assert.equal(response.status(), 200);
      const body = await page.locator('body').innerText();
      const row = { name, status: response.status(), title: await page.title() };
      if (name === 'guide') {
        assert(body.includes('湖南美术馆') && body.includes('湖南烈士公园'));
        assert(body.includes('生成不会自动采用'));
        row.recommendedRealPlaces = true;
      }
      if (name === 'park') {
        const payload = JSON.parse(await page.locator('#map-panel-data').textContent());
        const point = payload.points.find(x => x.code === 'CS-REAL-32');
        assert.equal(point.coordinate_system, 'WGS84');
        assert.equal(point.entrance_verified, false);
        assert.equal(point.longitude, 112.995);
        assert.equal(point.latitude, 28.2180555556);
        assert.equal(await page.locator('[data-map-canvas]').evaluate(x => x.hidden), true);
        row.referencePoint = { code: point.code, crs: point.coordinate_system, entranceVerified: point.entrance_verified };
      }
      summary.pages.push(row);
      await page.screenshot({ path: path.join(output, name + '-desktop.png'), fullPage: true });
    }
    await page.setViewportSize({ width: 390, height: 844 });
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.screenshot({ path: path.join(output, 'park-mobile.png'), fullPage: true });
    assert.equal(summary.externalRequestCountBeforeManualLoad, 0);
    assert.equal(summary.pageErrorCount, 0);
    summary.mobileHasNoHorizontalOverflow = true;
    fs.writeFileSync(path.join(output, 'summary.json'), JSON.stringify(summary, null, 2));
    process.stdout.write(JSON.stringify(summary, null, 2) + '\n');
  } finally {
    await browser.close();
  }
})().catch(error => { process.stderr.write(error.name + ': ' + error.message + '\n'); process.exitCode = 1; });

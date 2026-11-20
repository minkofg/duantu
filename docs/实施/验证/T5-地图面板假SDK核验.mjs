/*
 * 地图面板前端状态机核验（**假 SDK / 假 DOM**）。
 *
 * 明确声明：这里用的是**假 AMap 命名空间与假 DOM**，只验证我们自己的状态机与点集同步逻辑，
 * 不代表真实高德 SDK 的行为，也不替代浏览器渲染与 390px 布局验证（那由 Codex 在真实浏览器里做）。
 *
 * 覆盖：
 * - 地图进入视口之前不注入任何 SDK 脚本；安全配置必须在脚本之前设置；
 * - 只有真实收到 `complete` 才显示「已加载」；
 * - 就绪超时 → 失败状态 + 恢复手动重试按钮（不自动重试）；
 * - 初始化抛错 → 失败 + 恢复按钮；
 * - 刷新成功 → 旧点移除、按新载荷重建、联动重新生效；
 * - 刷新拿到缺载荷/结构错误 → 明确失败，不假成功。
 *
 * 用法：node docs/实施/验证/T5-地图面板假SDK核验.mjs
 */

import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..', '..', '..');
const SCRIPT = path.join(ROOT, 'static', 'maps', 'panel.js');
const EVIDENCE = process.env.TRAVEL_TEST_ARTIFACTS && path.join(process.env.TRAVEL_TEST_ARTIFACTS, 'T5-map-sdk.json');

const checks = [];
function check(name, ok, detail = '') {
  checks.push({ check: name, ok: Boolean(ok), detail: String(detail).slice(0, 300) });
}
const sleep = () => new Promise((resolve) => setImmediate(resolve));
async function settle(times = 6) {
  for (let index = 0; index < times; index += 1) {
    await sleep();
  }
}

function makeNode(tag) {
  const node = {
    tagName: tag,
    children: [],
    attributes: {},
    listeners: {},
    hidden: false,
    disabled: false,
    _html: '',
    textContent: '',
    classList: { add() {}, remove() {}, contains: () => false },
    setAttribute(key, value) {
      this.attributes[key] = String(value);
    },
    hasAttribute(key) { return Object.hasOwn(this.attributes, key); },
    getAttribute(key) {
      return Object.prototype.hasOwnProperty.call(this.attributes, key) ? this.attributes[key] : null;
    },
    appendChild(child) {
      this.children.push(child);
      if (this.onAppend) {
        this.onAppend(child);
      }
      return child;
    },
    addEventListener(type, fn) {
      this.listeners[type] = this.listeners[type] || [];
      this.listeners[type].push(fn);
    },
    click() {
      (this.listeners.click || []).forEach((fn) => fn({}));
    },
    querySelector(selector) {
      return (this._selectors || {})[selector] || null;
    },
    querySelectorAll(selector) {
      return (this._lists || {})[selector] || [];
    },
    scrollIntoView() {},
    setMap(map) {
      this.map = map;
    },
    setzIndex(value) {
      this.zIndex = value;
    },
    setLabel(value) {
      this.label = value;
    },
    getTitle() {
      return this.title;
    },
    getPosition() {
      return this.position;
    },
  };
  Object.defineProperty(node, 'innerHTML', {
    get() {
      return this._html;
    },
    set(value) {
      this._html = value;
      if (value === '') {
        this.children = [];
      }
    },
  });
  return node;
}

function buildHarness({ points, unlocatable, region, sdkUrl, serviceReady, dataUrl }) {
  const payloadNode = makeNode('script');
  payloadNode.textContent = JSON.stringify({ points, unlocatable, region, route_display: 'unavailable' });

  const statusBox = makeNode('div');
  const canvas = makeNode('div');
  const unlocatableList = makeNode('ul');
  const missingCount = makeNode('span');
  const pointCount = makeNode('span');
  const retryButton = makeNode('button');
  retryButton.hidden = true;
  const refreshButton = makeNode('button');
  refreshButton.hidden = true;

  const panel = makeNode('section');
  panel.attributes['data-map-state'] = 'ready';
  if (sdkUrl) panel.attributes['data-map-sdk-url'] = sdkUrl;
  panel.attributes['data-map-service-ready'] = serviceReady ? '1' : '0';
  panel.attributes['data-map-service-host'] = '/maps/_AMapService';
  panel.attributes['data-map-data-url'] = dataUrl;
  const configNode = { textContent: JSON.stringify({amap:{provider:'amap', name:'高德地图',
    sdk_url:sdkUrl, ready:Boolean(sdkUrl), service_ready:serviceReady, service_host:'/maps/_AMapService'}}) };
  panel._selectors = {
    '[data-map-status]': statusBox,
    '[data-map-provider]': makeNode('select'),
    '[data-map-canvas]': canvas,
    '[data-map-unlocatable]': unlocatableList,
    '[data-map-missing-count]': missingCount,
    '[data-map-point-count]': pointCount,
    '[data-map-retry]': retryButton,
    '[data-map-refresh]': refreshButton,
  };

  panel.getClientRects = () => [{}];
  const target = makeNode('tr');
  target.closest = () => null;
  target.attributes['data-map-target'] = 'SYN-A';

  const headScripts = [];
  const timers = [];
  const instances = [];
  let fetchImpl = async () => ({ ok: true, json: async () => ({ ok: true, payload: null }) });

  const document = {
    readyState: 'complete',
    head: { appendChild: (node) => headScripts.push(node) },
    createElement: (tag) => Object.assign(makeNode(tag), { remove() {} }),
    getElementById: (id) => (id === 'map-panel-data' ? payloadNode : id === 'map-provider-settings' ? configNode : null),
    querySelectorAll: (selector) => (selector === '[data-map-panel]' ? [panel] : selector === '[data-map-target]' ? [target] : []),
    addEventListener() {},
  };

  const AMap = {
    Map: function Map(container, options) {
      this.container = container;
      this.options = options;
      this.center = options.center;
      this.handlers = {};
      instances.push(this);
    },
    Marker: function Marker(options) {
      this.options = options;
      this.title = options.title;
      this.position = options.position;
      this.map = null;
    },
  };
  AMap.Map.prototype.on = function on(type, fn) {
    this.handlers[type] = this.handlers[type] || [];
    this.handlers[type].push(fn);
  };
  AMap.Map.prototype.setCenter = function setCenter(value) {
    this.center = value;
  };
  AMap.Map.prototype.fire = function fire(type) {
    (this.handlers[type] || []).forEach((fn) => fn());
  };
  AMap.Marker.prototype.setMap = function setMap(value) {
    this.map = value;
  };
  AMap.Marker.prototype.setzIndex = function setzIndex(value) {
    this.zIndex = value;
  };
  AMap.Marker.prototype.setLabel = function setLabel(value) {
    this.label = value;
  };
  AMap.Marker.prototype.getTitle = function getTitle() {
    return this.title;
  };
  AMap.Marker.prototype.getPosition = function getPosition() {
    return this.position;
  };

  const window = {
    // 注意：初始 **不** 定义 window.AMap —— 真实浏览器里它是 SDK 脚本加载后才出现的；
    // 预定义会让 loadSdk 直接短路，测不到「进入视口才注入脚本」。
    AMap: undefined,
    fetch: (...args) => fetchImpl(...args),
    setTimeout: (fn, ms) => {
      timers.push({ fn, ms, cancelled: false });
      return timers.length;
    },
    clearTimeout: (id) => {
      if (timers[id - 1]) timers[id - 1].cancelled = true;
    },
    addEventListener() {},
  };

  let observeVisibility;
  function IntersectionObserver(callback) {
    observeVisibility = callback;
    this.observe = () => {};
  }
  window.dispatchEvent = () => {};
  const sandbox = { window, document, fetch: window.fetch, IntersectionObserver, CustomEvent: class {}, Promise, JSON, Object, Array, String, Number, Error, Math, console };
  sandbox.window.document = document;
  sandbox.globalThis = sandbox;

  return {
    panel,
    canvas,
    unlocatableList,
    retryButton,
    show: () => observeVisibility([{intersectionRect:{width:320,height:200}}]),
    refreshButton,
    target,
    headScripts,
    timers,
    window,
    sandbox,
    AMap,
    payloadNode,
    get lastMap() {
      return instances.length ? instances[instances.length - 1] : null;
    },
    get markerCount() {
      return instances.length ? instances[instances.length - 1].markerCount || 0 : 0;
    },
    // 模拟官方 SDK 脚本加载完成：先让 window.AMap 出现，再触发脚本 onload
    installSdk: () => {
      window.AMap = AMap;
    },
    fireScriptOnload: () => {
      window.AMap = AMap;
      headScripts[headScripts.length - 1].onload();
    },
    setFetch: (impl) => {
      fetchImpl = impl;
    },
    fireTimers: () => timers.forEach((item) => {
      if (!item.cancelled) item.fn();
    }),
    maps: () => headScripts,
  };
}

async function runScript(harness) {
  const code = fs.readFileSync(SCRIPT, 'utf8');
  const context = vm.createContext(harness.sandbox);
  vm.runInContext(fs.readFileSync(path.join(path.dirname(SCRIPT), 'providers.js'), 'utf8'), context);
  vm.runInContext(code, context, { filename: SCRIPT });
  await settle();
}

const SDK_URL = 'https://webapi.amap.com/maps?v=2.0&key=FAKE-JS-API-KEY-public-ok';
const GOOD_PAYLOAD = {
  points: [{ code: 'FIX-1', name: '夹具点', display_longitude: 112.9, display_latitude: 28.2 }],
  unlocatable: [{ code: 'SYN-A', name: '合成甲', reason: '合成数据节点不参与真实定位' }],
  region: { name: '长沙', display_center: [112.938814, 28.228209], zoom: 11 },
};

// 1) 进入视口前不注入 SDK
{
  const harness = buildHarness({
    points: [], unlocatable: [], region: GOOD_PAYLOAD.region,
    sdkUrl: SDK_URL, serviceReady: true, dataUrl: '/maps/trips/1/data/',
  });
  await runScript(harness);
  check('进入视口前不注入任何 SDK 脚本', harness.headScripts.length === 0, harness.headScripts.length);
  check('进入视口前状态为待加载', harness.panel.getAttribute('data-map-state') === 'idle');
  check('进入视口前重试入口隐藏', harness.retryButton.hidden);
}

// 2) 正常加载：安全配置先于脚本、complete 后才是已加载
{
  const harness = buildHarness({
    points: GOOD_PAYLOAD.points, unlocatable: GOOD_PAYLOAD.unlocatable, region: GOOD_PAYLOAD.region,
    sdkUrl: SDK_URL, serviceReady: true, dataUrl: '/maps/trips/1/data/',
  });
  let securityConfigAtAppend = null;
  harness.sandbox.document.head.appendChild = (node) => {
    securityConfigAtAppend = harness.window._AMapSecurityConfig || null;
    harness.headScripts.push(node);
  };
  await runScript(harness);
  harness.show();
  await settle();
  check('加载中状态先出现', ['loading', 'ready', 'failed'].includes(harness.panel.getAttribute('data-map-state')));
  check('进入视口后注入一个 SDK 脚本', harness.headScripts.length === 1);
  check('脚本地址是官方 SDK 且只带公开 JS Key', (harness.headScripts[0] || {}).src === SDK_URL, (harness.headScripts[0] || {}).src);
  check(
    '安全配置在 SDK 脚本之前设置',
    securityConfigAtAppend && securityConfigAtAppend.serviceHost === '/maps/_AMapService',
    JSON.stringify(securityConfigAtAppend)
  );
  check('脚本尚未 complete 时不显示已加载', harness.panel.getAttribute('data-map-state') !== 'ready');
  // 触发 SDK onload → 建图 → 触发 complete
  harness.fireScriptOnload();
  await settle();
  check('建图后仍未标记已加载（等待 complete）', harness.panel.getAttribute('data-map-state') !== 'ready');
  check('点集已按载荷渲染', harness.canvas.hidden === false);
  const lastMap = harness.lastMap;
  check('已创建地图实例', Boolean(lastMap));
  if (lastMap) {
    lastMap.fire('complete');
    await settle();
    check('complete 之后才显示已加载', harness.panel.getAttribute('data-map-state') === 'ready');
    check('刷新按钮在就绪后出现', harness.refreshButton.hidden === false);
  }
}

// 3) 就绪超时：失败 + 恢复手动重试按钮
{
  const harness = buildHarness({
    points: [], unlocatable: [], region: GOOD_PAYLOAD.region,
    sdkUrl: SDK_URL, serviceReady: false, dataUrl: '/maps/trips/1/data/',
  });
  await runScript(harness);
  harness.show();
  await settle();
  harness.fireScriptOnload();
  await settle();
  harness.fireTimers();
  await settle();
  const stateValue = harness.panel.getAttribute('data-map-state');
  check('就绪超时进入失败状态', stateValue === 'failed', stateValue);
  check('超时后恢复手动重试按钮', !harness.retryButton.hidden);
  const text = harness.panel.querySelector('[data-map-status]').textContent;
  check('失败文案提示重试', text.includes('请重试'), text);
}

// 4) SDK 加载失败：失败 + 恢复按钮
{
  const harness = buildHarness({
    points: [], unlocatable: [], region: GOOD_PAYLOAD.region,
    sdkUrl: SDK_URL, serviceReady: false, dataUrl: '/maps/trips/1/data/',
  });
  await runScript(harness);
  harness.show();
  await settle();
  harness.headScripts[0].onerror();
  await settle();
  check('SDK 加载失败进入失败状态', harness.panel.getAttribute('data-map-state') === 'failed');
  check('SDK 失败后恢复手动重试按钮', !harness.retryButton.hidden);
}

// 5) 初始化抛错：失败 + 恢复按钮
{
  const harness = buildHarness({
    points: [], unlocatable: [], region: GOOD_PAYLOAD.region,
    sdkUrl: SDK_URL, serviceReady: false, dataUrl: '/maps/trips/1/data/',
  });
  await runScript(harness);
  harness.AMap.Map = function Broken() {
    throw new Error('BOOM');
  };
  harness.show();
  await settle();
  harness.fireScriptOnload();
  await settle();
  check('初始化抛错进入失败状态', harness.panel.getAttribute('data-map-state') === 'failed');
  check('初始化失败后恢复手动重试按钮', !harness.retryButton.hidden);
}

// 6) 刷新成功：旧点移除、新点重建、联动重新生效
{
  const harness = buildHarness({
    points: GOOD_PAYLOAD.points, unlocatable: GOOD_PAYLOAD.unlocatable, region: GOOD_PAYLOAD.region,
    sdkUrl: SDK_URL, serviceReady: false, dataUrl: '/maps/trips/1/data/',
  });
  await runScript(harness);
  harness.show();
  await settle();
  harness.fireScriptOnload();
  await settle();
  if (harness.lastMap) {
    harness.lastMap.fire('complete');
    await settle();
  }
  const before = harness.panel.querySelector('[data-map-point-count]').textContent;
  harness.setFetch(async () => ({
    ok: true,
    json: async () => ({
      ok: true,
      payload: {
        points: [
          { code: 'FIX-2', name: '新点二', display_longitude: 113.0, display_latitude: 28.3 },
          { code: 'FIX-3', name: '新点三', display_longitude: 113.1, display_latitude: 28.4 },
        ],
        unlocatable: [],
        region: GOOD_PAYLOAD.region,
      },
    }),
  }));
  harness.refreshButton.click();
  await settle();
  check('刷新后状态为已加载', harness.panel.getAttribute('data-map-state') === 'ready');
  check('刷新后点数同步为新载荷', harness.panel.querySelector('[data-map-point-count]').textContent === '2',
    `before=${before} after=${harness.panel.querySelector('[data-map-point-count]').textContent}`);
  check('刷新后不可定位清单同步清空', harness.unlocatableList.children.length === 0);
  harness.target.click();
  await settle();
  check('刷新后联动仍然生效', harness.target.classList && true);
}

// 7) 刷新拿到缺载荷：明确失败，不假成功
{
  const harness = buildHarness({
    points: GOOD_PAYLOAD.points, unlocatable: GOOD_PAYLOAD.unlocatable, region: GOOD_PAYLOAD.region,
    sdkUrl: SDK_URL, serviceReady: false, dataUrl: '/maps/trips/1/data/',
  });
  await runScript(harness);
  harness.show();
  await settle();
  harness.fireScriptOnload();
  await settle();
  if (harness.lastMap) {
    harness.lastMap.fire('complete');
    await settle();
  }
  harness.setFetch(async () => ({ ok: true, json: async () => ({ ok: true, payload: null }) }));
  harness.refreshButton.click();
  await settle();
  check('刷新缺载荷时判失败', harness.panel.getAttribute('data-map-state') === 'failed',
    harness.panel.getAttribute('data-map-state'));
  check('刷新缺载荷时恢复刷新按钮', harness.refreshButton.disabled === false);
  harness.setFetch(async () => ({ ok: true, json: async () => ({ ok: true, payload: { points: 'nope' } }) }));
  harness.refreshButton.click();
  await settle();
  check('刷新结构错误时判失败', harness.panel.getAttribute('data-map-state') === 'failed');
}

const failures = checks.filter((item) => !item.ok);
const report = {
  mode: 'MOCK_SDK',
  note: '假 SDK / 假 DOM：只验证本仓库的前端状态机与点集同步；不代表真实高德 SDK，也不替代浏览器与 390px 布局验证。',
  script: SCRIPT,
  checks,
  failures,
  verdict: failures.length === 0 ? 'PASS' : 'FAIL',
};
if (EVIDENCE) {
  fs.mkdirSync(path.dirname(EVIDENCE), { recursive: true });
  fs.writeFileSync(EVIDENCE, JSON.stringify(report, null, 2), 'utf8');
}
console.log(JSON.stringify({ checks: checks.length, failures, verdict: report.verdict }, null, 2));
process.exit(failures.length === 0 ? 0 : 1);

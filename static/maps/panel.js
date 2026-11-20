/*
 * 地图面板：可见时自动加载、明确状态、不自动重试。
 *
 * 约束（与派发一致）：
 * - 地图面板可见时才请求官方 SDK；刷新按钮只重新取一次服务端数据；
 * - 访客仅用 localStorage 记住地图服务名称，不存坐标、地图数据或定位轨迹；
 * - 仅执行页允许用户主动开启定位，实时坐标只用于当前页面的标记；
 * - 加载失败或就绪超时只显示失败状态，**不自动重试**，并恢复手动重试按钮；
 * - 只有真实收到地图 `complete` 事件才显示「已加载」；
 * - 刷新成功必须**同步点集**：移除旧点、按新载荷重建并重新绑定联动；
 * - 载荷缺失或结构不对一律判失败，不能假成功；
 * - 不隐藏官方 logo / 版权。
 */
(function () {
  'use strict';

  var SDK_TIMEOUT_MS = 12000;

  var state = {
    map: null,
    markers: [],
    markerByCode: {},
    pinsByCode: {},
    routeLines: [],
    selectedCode: null,
    targetsBound: false,
    api: null, provider: "amap", providerConfigs: {}, locationCleanup: null
  };

  function setState(panel, value, text) {
    panel.setAttribute('data-map-state', value);
    var box = panel.querySelector('[data-map-status]');
    if (box && typeof text === 'string') {
      box.textContent = text;
    }
  }

  function payloadFromPage() {
    var node = document.getElementById('map-panel-data');
    if (!node) {
      return null;
    }
    try {
      return JSON.parse(node.textContent || 'null');
    } catch (error) {
      return null;
    }
  }

  function validatePayload(payload) {
    if (!payload || typeof payload !== 'object') {
      throw new Error('PAYLOAD_MISSING');
    }
    if (!Array.isArray(payload.points)) {
      throw new Error('PAYLOAD_POINTS_INVALID');
    }
    if (!Array.isArray(payload.unlocatable)) {
      throw new Error('PAYLOAD_UNLOCATABLE_INVALID');
    }
    if (!payload.region || typeof payload.region !== 'object') {
      throw new Error('PAYLOAD_REGION_INVALID');
    }
    var center = payload.region.display_center;
    if (!Array.isArray(center) || center.length !== 2 || !center.every(Number.isFinite)) {
      throw new Error('REGION_CENTER_INVALID');
    }
    if (payload.points.some(function (point) {
      return !Number.isFinite(point.display_longitude) || !Number.isFinite(point.display_latitude);
    })) {
      throw new Error('POINT_COORDINATES_INVALID');
    }
    return payload;
  }

  function renderUnlocatable(panel, payload) {
    var list = panel.querySelector('[data-map-unlocatable]');
    if (list) {
      list.innerHTML = '';
      payload.unlocatable.forEach(function (item) {
        var li = document.createElement('li');
        li.textContent = item.name + '（' + item.code + '）：' + item.reason;
        list.appendChild(li);
      });
    }
    var missing = panel.querySelector('[data-map-missing-count]');
    if (missing) {
      missing.textContent = String(payload.unlocatable.length);
    }
    var count = panel.querySelector('[data-map-point-count]');
    if (count) {
      count.textContent = String(payload.points.length);
    }
  }

  function clearMarkers() {
    state.markers.concat(state.routeLines).forEach(function (marker) {
      if (marker && typeof marker.setMap === 'function') {
        marker.setMap(null);
      }
    });
    state.markers = [];
    state.markerByCode = {};
    state.pinsByCode = {};
    state.routeLines = [];
  }

  function renderAttribution(panel, payload) {
    var list = panel.querySelector('[data-map-sources]');
    if (!list) {
      return;
    }
    list.innerHTML = '';
    payload.points.forEach(function (point) {
      var li = document.createElement('li');
      var label = document.createElement('span');
      label.textContent = point.name + '：来源参考位置；入口/停车点未核实。';
      li.appendChild(label);
      if (point.coordinate_source_url) {
        li.appendChild(document.createTextNode(' '));
        var link = document.createElement('a');
        link.href = point.coordinate_source_url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = point.coordinate_source || '查看位置来源';
        li.appendChild(link);
      } else if (point.coordinate_source) {
        li.appendChild(document.createTextNode(' ' + point.coordinate_source));
      }
      list.appendChild(li);
    });
  }

  function fitRoute() {
    var overlays = state.markers.concat(state.routeLines);
    if (overlays.length && state.map && typeof state.map.setFitView === 'function') {
      state.map.setFitView(overlays, false, [42, 44, 42, 44], 15);
    }
  }

  function timeLabel(seconds) {
    var minutes = Math.ceil(seconds / 60);
    return minutes >= 60 ? Math.floor(minutes / 60) + ' 小时 ' + minutes % 60 + ' 分钟' : minutes + ' 分钟';
  }

  function routeStatus(payload) {
    var shown = (payload.route_segments || []).length;
    if (shown && shown < payload.drive_leg_count) return '部分路段暂不可绘制';
    if (shown) return shown + ' 段驾车路线';
    if (payload.drive_leg_count) return '暂无可显示的驾车路线';
    return '地图已加载，点击景点可高亮对应位置。';
  }

  function renderRoute(panel, payload) {
    var segments = payload.route_segments || [];
    var names = Object.fromEntries(payload.points.map(function (point) { return [point.code, point.name]; }));
    segments.forEach(function (segment) {
      var line = new state.api.Polyline({
        path: segment.path,
        strokeColor: segment.returning ? '#c26b18' : '#2869df',
        strokeWeight: segment.returning ? 5 : 7,
        strokeStyle: segment.returning ? 'dashed' : 'solid',
        strokeDasharray: [10, 6],
        strokeOpacity: 0.94,
        lineJoin: 'round',
        lineCap: 'round',
        isOutline: true,
        outlineColor: '#fff',
        borderWeight: 2,
        showDir: true,
        zIndex: segment.returning ? 52 : 51
      });
      line.setMap(state.map);
      line.on('click', function () {
        var from = names[segment.from] || '出发位置';
        var to = names[segment.to] || '到达位置';
        setState(panel, 'ready', from + ' → ' + to + ' · ' + timeLabel(segment.seconds));
      });
      state.routeLines.push(line);
    });
    var legend = panel.querySelector('[data-map-route-legend]');
    if (legend) {
      legend.hidden = !segments.length;
      legend.querySelector('[data-map-outbound]').hidden = !segments.some(function (segment) { return !segment.returning; });
      legend.querySelector('[data-map-return]').hidden = !segments.some(function (segment) { return segment.returning; });
      if (segments.length && segments.length === payload.drive_leg_count) {
        var seconds = segments.reduce(function (total, segment) { return total + segment.seconds; }, 0);
        legend.querySelector('[data-map-estimate]').textContent = '驾车约 ' + timeLabel(seconds);
      } else {
        legend.querySelector('[data-map-estimate]').textContent = '';
      }
    }
  }

  function renderPoints(panel, payload) {
    if (!state.map) {
      throw new Error('MAP_NOT_READY');
    }
    clearMarkers();
    var workspace = panel.hasAttribute('data-route-map');
    if (workspace) renderRoute(panel, payload);
    payload.points.forEach(function (point) {
      var options = {
        position: [point.display_longitude, point.display_latitude],
        title: point.name
      };
      if (workspace) {
        var pin = document.createElement('span');
        pin.className = 'route-map-pin';
        pin.classList.toggle('is-origin', point.kind === 'origin');
        pin.classList.toggle('is-current', Boolean(point.is_current));
        pin.textContent = point.kind === 'origin' ? '起' : point.order_index != null ? String(point.order_index + 1) : '现';
        pin.setAttribute('aria-label', point.name);
        options.content = pin;
        options.anchor = 'center';
        state.pinsByCode[point.code] = pin;
      } else {
        options.label = { content: point.name, direction: 'right' };
      }
      var marker = new state.api.Marker(options);
      marker.setMap(state.map);
      if (typeof marker.on === 'function') {
        marker.on('click', function () {
          if (panel.querySelector('[data-public-map-preview]')) state.selectedCode = point.code;
          selectMarker(panel, point.code, false);
          window.dispatchEvent(new CustomEvent('travel:focus-stop', { detail: { code: point.code } }));
        });
      }
      state.markers.push(marker);
      state.markerByCode[point.code] = marker;
    });
    renderAttribution(panel, payload);
  }

  function selectMarker(panel, code, center) {
    Object.keys(state.markerByCode).forEach(function (key) {
      var marker = state.markerByCode[key];
      var selected = key === code;
      if (typeof marker.setzIndex === 'function') marker.setzIndex(selected ? 200 : 100);
      if (state.pinsByCode[key]) {
        state.pinsByCode[key].classList.toggle('is-selected', selected);
      } else if (typeof marker.setLabel === 'function') {
        marker.setLabel(selected ? { content: marker.getTitle(), direction: 'right' } : null);
      }
      if (selected && center && state.map && typeof marker.getPosition === 'function') {
        state.map.setCenter(marker.getPosition());
      }
    });
    var marker = state.markerByCode[code];
    if (marker && panel.hasAttribute('data-route-map')) setState(panel, 'ready', marker.getTitle());
  }

  function bindTargets(panel) {
    if (state.targetsBound) {
      return;
    }
    state.targetsBound = true;
    var targets = document.querySelectorAll('[data-map-target]');
    Array.prototype.forEach.call(targets, function (node) {
      node.classList.add('map-target');
      node.addEventListener('click', function () {
        var code = node.getAttribute('data-map-target');
        window.dispatchEvent(new CustomEvent('travel:show-map'));
        if (!state.map && panel.getAttribute('data-map-state') === 'idle') {
          var payload = payloadFromPage();
          var known = payload && payload.points.some(function (point) { return point.code === code; });
          var message = known ? '地图可见时会自动加载。' : '这个景点暂时没有可用的参考位置。';
          var box = panel.querySelector('[data-map-status]');
          if (box) { box.textContent = message; }
        }
        state.selectedCode = code;
        selectMarker(panel, code, true);
        var highlighted = document.querySelectorAll('.map-target.is-highlighted, .route-stop.is-highlighted');
        Array.prototype.forEach.call(highlighted, function (item) {
          item.classList.remove('is-highlighted');
        });
        node.classList.add('is-highlighted');
        var card = node.closest('[data-stop-code]');
        if (card) { card.classList.add('is-highlighted'); }
        var canvas = panel.querySelector('[data-map-canvas]');
        var destination = canvas && !canvas.hidden ? canvas : panel;
        if (destination.scrollIntoView) destination.scrollIntoView({ block: 'nearest' });
      });
    });
  }

  function loadSdk(panel) {
    var config = state.providerConfigs[state.provider];
    return window.TravelMapProviders.load(config).then(function (api) { state.api = api; });
  }

  function initialiseMap(panel, latestPayload) {
    return new Promise(function (resolve, reject) {
      var payload;
      try {
        payload = validatePayload(latestPayload || payloadFromPage());
      } catch (error) {
        reject(error);
        return;
      }
      var container = panel.querySelector('[data-map-canvas]');
      if (!container) {
        reject(new Error('CANVAS_MISSING'));
        return;
      }
      container.hidden = false;
      var settled = false;
      var timer = window.setTimeout(function () {
        if (settled) {
          return;
        }
        settled = true;
        reject(new Error('MAP_READY_TIMEOUT'));
      }, SDK_TIMEOUT_MS);

      try {
        var region = payload.region || {};
        var options = {
          zoom: region.zoom || 11,
          center: region.display_center,
          viewMode: '2D'
        };
        if (panel.hasAttribute('data-route-map')) {
          options.mapStyle = 'amap://styles/whitesmoke';
          options.features = ['bg', 'road', 'building'];
        }
        state.map = new state.api.Map(container, options);
        renderUnlocatable(panel, payload);
        renderPoints(panel, payload);
        bindTargets(panel);
        if (typeof state.map.on === 'function') {
          state.map.on('complete', function () {
            if (settled) {
              return;
            }
            settled = true;
            window.clearTimeout(timer);
            fitRoute();
            resolve(payload);
          });
        } else {
          settled = true;
          window.clearTimeout(timer);
          fitRoute();
          resolve(payload);
        }
      } catch (error) {
        settled = true;
        window.clearTimeout(timer);
        reject(error);
      }
    });
  }

  function refreshData(panel) {
    var url = panel.getAttribute('data-map-data-url') || '';
    if (!url) {
      return Promise.reject(new Error('DATA_URL_MISSING'));
    }
    return window
      .fetch(url, { credentials: 'same-origin', cache: 'no-store' })
      .then(function (response) {
        if (!response.ok) {
          throw new Error('DATA_' + response.status);
        }
        return response.json();
      })
      .then(function (body) {
        if (!body || body.ok !== true) {
          throw new Error('DATA_BODY_INVALID');
        }
        return validatePayload(body.payload);
      });
  }

  // Match maps/coordinates.py for the AMap overlay. See tools/coordtransform-LICENSE.txt.
  function liveMapCoordinates(longitude, latitude) {
    if (longitude < 72.004 || longitude > 137.8347 || latitude < 0.8293 || latitude > 55.8271) {
      return [longitude, latitude];
    }
    var x = longitude - 105;
    var y = latitude - 35;
    var pi = Math.PI;
    var sin = Math.sin;
    var common = (20 * sin(6 * x * pi) + 20 * sin(2 * x * pi)) * 2 / 3;
    var dlat = -100 + 2 * x + 3 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x));
    dlat += common + (20 * sin(y * pi) + 40 * sin(y * pi / 3)) * 2 / 3;
    dlat += (160 * sin(y * pi / 12) + 320 * sin(y * pi / 30)) * 2 / 3;
    var dlng = 300 + x + 2 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x));
    dlng += common + (20 * sin(x * pi) + 40 * sin(x * pi / 3)) * 2 / 3;
    dlng += (150 * sin(x * pi / 12) + 300 * sin(x * pi / 30)) * 2 / 3;
    var radians = latitude * pi / 180;
    var eccentricity = 0.00669342162296594323;
    var radius = 6378245.0;
    var magic = 1 - eccentricity * sin(radians) ** 2;
    dlat *= 180 * magic ** 1.5 / (radius * (1 - eccentricity) * pi);
    dlng *= 180 * Math.sqrt(magic) / (radius * Math.cos(radians) * pi);
    return [longitude + dlng, latitude + dlat];
  }

  function enableLiveLocation(panel, map) {
    var button = panel.querySelector('[data-map-location]');
    if (!button) return;
    var recenter = panel.querySelector('[data-map-recenter]');
    var status = panel.querySelector('[data-map-location-status]');
    var controller = new AbortController();
    var watchId = null;
    var tracking = false;
    var generation = 0;
    var marker = null;
    var following = true;

    function stop() {
      generation += 1;
      tracking = false;
      if (watchId !== null) window.navigator.geolocation.clearWatch(watchId);
      watchId = null;
      if (marker) marker.setMap(null);
      marker = null;
      recenter.hidden = true;
      status.textContent = '';
      button.textContent = '显示我的位置';
    }

    function pauseFollowing() {
      following = false;
      recenter.hidden = !marker;
    }

    button.hidden = false;
    button.addEventListener('click', function () {
      if (tracking) {
        stop();
        return;
      }
      if (!window.isSecureContext) {
        status.textContent = '请用 HTTPS 地址打开网页后再定位。';
        return;
      }
      if (!window.navigator.geolocation) {
        status.textContent = '当前浏览器无法定位。';
        return;
      }
      following = true;
      tracking = true;
      var token = ++generation;
      status.textContent = '正在获取你的位置…';
      button.textContent = '停止定位';
      var requestId = window.navigator.geolocation.watchPosition(function (position) {
        if (!tracking || token !== generation) return;
        var coords = liveMapCoordinates(position.coords.longitude, position.coords.latitude);
        if (marker) {
          marker.setPosition(coords);
        } else {
          var dot = document.createElement('span');
          dot.className = 'map-location-dot';
          dot.setAttribute('role', 'img');
          dot.setAttribute('aria-label', '我的位置');
          marker = new state.api.Marker({
            position: coords, content: dot, title: '我的位置', anchor: 'center', zIndex: 300
          });
          marker.setMap(map);
        }
        if (following) map.setCenter(coords);
        recenter.hidden = following;
        status.textContent = '位置已更新，蓝点是你的位置。';
      }, function (error) {
        if (!tracking || token !== generation) return;
        if (error.code === 1) {
          stop();
          status.textContent = '定位权限未开启，请在浏览器中允许定位后重试。';
          return;
        }
        if (marker) {
          status.textContent = '定位暂不可用，蓝点显示上次位置。';
        } else {
          stop();
          status.textContent = error.code === 3 ? '定位超时，请重试。' : '定位暂不可用，请稍后重试。';
        }
      }, { enableHighAccuracy: true, timeout: 12000 });
      if (tracking && token === generation) watchId = requestId;
      else window.navigator.geolocation.clearWatch(requestId);
    }, { signal: controller.signal });
    recenter.addEventListener('click', function () {
      following = true;
      recenter.hidden = true;
      if (marker) map.setCenter(marker.getPosition());
    }, { signal: controller.signal });
    map.on('dragstart', pauseFollowing);
    panel.querySelector('[data-map-fit]').addEventListener('click', pauseFollowing, { signal: controller.signal });
    window.addEventListener('pagehide', stop);
    return function () { stop(); controller.abort(); window.removeEventListener('pagehide', stop); };
  }

  function init(panel) {
    bindTargets(panel);
    var providerSelect = panel.querySelector('[data-map-provider]');
    var settingsNode = document.getElementById('map-provider-settings');
    state.providerConfigs = settingsNode ? JSON.parse(settingsNode.textContent) : {};
    var authenticated = panel.getAttribute('data-map-authenticated') === '1';
    var preferred = panel.getAttribute('data-map-preferred') || 'amap';
    if (!authenticated) {
      try { preferred = localStorage.getItem('short-trip.map-provider') || 'amap'; } catch (ignore) {}
    }
    state.provider = preferred === 'baidu' ? 'baidu' : 'amap';
    providerSelect.value = state.provider;
    var retryButton = panel.querySelector('[data-map-retry]');
    var preferenceStatus = panel.querySelector('[data-map-preference-status]');
    var refreshButton = panel.querySelector('[data-map-refresh]');
    var fitButton = panel.querySelector('[data-map-fit]');
    var publicPreview = panel.querySelector('[data-public-map-preview]');
    var loadState = 'idle';
    var visible = false;
    var resumeInitialisation;
    var saving = false;
    var lastPayload;

    function applyProvider() {
      var config = state.providerConfigs[state.provider];
      if (!config) return;
      panel.setAttribute('data-map-provider-active', state.provider);
      loadState = 'idle';
      retryButton.hidden = true;
      if (refreshButton) refreshButton.hidden = true;
      if (fitButton) fitButton.hidden = true;
      setState(panel, config.ready ? 'idle' : config.state, config.ready ? '' : config.name + '尚未配置或未启用，可查看下方位置参考。');
      document.querySelectorAll('[data-map-navigation]').forEach(function (link) {
        link.href = link.getAttribute('data-' + state.provider + '-url');
        var label = config.name.replace('地图', '') + '导航';
        link.querySelector('[data-map-nav-label]').textContent = label + ' ↗';
        link.setAttribute('aria-label', label + '到' + link.getAttribute('data-place-name') + '的参考位置');
      });
    }
    applyProvider();
    providerSelect.addEventListener('change', function () {
      var next = providerSelect.value;
      var previous = state.provider;
      saving = true;
      preferenceStatus.textContent = '';
      providerSelect.disabled = true;
      var saved;
      if (authenticated) {
        var token = panel.querySelector('[name="csrfmiddlewaretoken"]').value;
        saved = fetch(panel.getAttribute('data-map-preference-url'), {
          method: 'POST', credentials: 'same-origin', headers: {'X-CSRFToken': token},
          body: new URLSearchParams({provider: next})
        }).then(function (response) { if (!response.ok) throw new Error('PREFERENCE_FAILED'); return response.json(); })
          .then(function (body) { if (!body.ok) throw new Error('PREFERENCE_FAILED'); });
      } else {
        saved = Promise.resolve().then(function () { localStorage.setItem('short-trip.map-provider', next); });
      }
      saved.then(function () {
        if (state.locationCleanup) { state.locationCleanup(); state.locationCleanup = null; }
        var locationButton = panel.querySelector('[data-map-location]');
        if (locationButton) locationButton.hidden = true;
        clearMarkers();
        if (state.map && state.map.destroy) state.map.destroy();
        state.map = null;
        panel.querySelector('[data-map-canvas]').hidden = true;
        if (publicPreview) publicPreview.hidden = false;
        var placeholder = panel.querySelector('[data-map-placeholder]');
        if (placeholder) placeholder.hidden = false;
        var legend = panel.querySelector('[data-map-route-legend]');
        if (legend) legend.hidden = true;
        state.provider = next;
        applyProvider();
        saving = false;
        providerSelect.disabled = false;
        loadWhenVisible();
      }).catch(function () {
        providerSelect.value = previous;
        providerSelect.disabled = false;
        saving = false;
        preferenceStatus.textContent = '地图偏好保存失败，请重新选择。';
        loadWhenVisible();
      });
    });

    if (fitButton) {
      fitButton.addEventListener('click', function () {
        state.selectedCode = null;
        selectMarker(panel, null, false);
        fitRoute();
        if (lastPayload) setState(panel, 'ready', routeStatus(lastPayload));
      });
    }

    function loadWhenVisible() {
      var config = state.providerConfigs[state.provider];
      if (!visible || saving || loadState !== 'idle' || !config || !config.ready) return;
      loadState = 'loading';
      retryButton.hidden = true;
      providerSelect.disabled = true;
      setState(panel, 'loading', '正在加载地图…');
      loadSdk(panel)
        .then(function () {
          if (panel.getClientRects().length && visible) return;
          return new Promise(function (resolve) { resumeInitialisation = resolve; });
        })
        .then(function () { return initialiseMap(panel, lastPayload); })
        .then(function (payload) {
          lastPayload = payload;
          loadState = 'ready';
          setState(panel, 'ready', routeStatus(payload));
          if (publicPreview) publicPreview.hidden = true;
          var placeholder = panel.querySelector('[data-map-placeholder]');
          if (placeholder) placeholder.hidden = true;
          if (fitButton) fitButton.hidden = false;
          if (state.selectedCode) selectMarker(panel, state.selectedCode, true);
          if (refreshButton) refreshButton.hidden = false;
          state.locationCleanup = enableLiveLocation(panel, state.map);
        })
        .catch(function () {
          loadState = 'failed';
          setState(panel, 'failed', '地图加载失败，请重试。');
          panel.querySelector('[data-map-canvas]').hidden = true;
          var legend = panel.querySelector('[data-map-route-legend]');
          if (legend) legend.hidden = true;
          clearMarkers();
          if (state.map && typeof state.map.destroy === 'function') state.map.destroy();
          state.map = null;
          retryButton.hidden = false;
        })
        .finally(function () { providerSelect.disabled = false; });
    }

    retryButton.addEventListener('click', function () {
      if (loadState !== 'failed' || saving) return;
      loadState = 'idle';
      loadWhenVisible();
    });

    new IntersectionObserver(function (entries) {
      var rect = entries[entries.length - 1].intersectionRect;
      visible = rect.width > 0 && rect.height > 0;
      if (!visible) return;
      if (resumeInitialisation) {
        resumeInitialisation();
        resumeInitialisation = null;
      }
      loadWhenVisible();
    }).observe(panel);

    if (refreshButton) {
      refreshButton.addEventListener('click', function () {
        refreshButton.disabled = true;
        providerSelect.disabled = true;
        setState(panel, 'loading', '正在刷新地图数据…');
        refreshData(panel)
          .then(function (payload) {
            lastPayload = payload;
            renderPoints(panel, payload);
            renderUnlocatable(panel, payload);
            fitRoute();
            setState(panel, 'ready', routeStatus(payload));
          })
          .catch(function (error) {
            setState(
              panel,
              'failed',
              '刷新失败，请重试。'
            );
          })
          .then(function () {
            refreshButton.disabled = false;
            providerSelect.disabled = false;
          });
      });
    }


  }

  function boot() {
    var panels = document.querySelectorAll('[data-map-panel]');
    Array.prototype.forEach.call(panels, init);
    window.addEventListener('resize', function () {
      if (state.map && typeof state.map.resize === 'function') {
        state.map.resize();
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();

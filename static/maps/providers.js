/* Official SDK adapters. BD-09 projection follows coordtransform (MIT),
 * see tools/coordtransform-LICENSE.txt. All input coordinates remain GCJ-02; only Baidu display
 * coordinates are projected to BD-09. No provider data or live position is stored. */
(function () {
  'use strict';
  var pending = {};
  function bd(coords) {
    var x = coords[0], y = coords[1], k = Math.PI * 3000 / 180;
    var z = Math.sqrt(x * x + y * y) + 0.00002 * Math.sin(y * k);
    var theta = Math.atan2(y, x) + 0.000003 * Math.cos(x * k);
    return [z * Math.cos(theta) + 0.0065, z * Math.sin(theta) + 0.006];
  }
  function point(coords) {
    var p = bd(coords);
    return new window.BMapGL.Point(p[0], p[1]);
  }
  function baiduApi() {
    var B = window.BMapGL;
    function Map(container, options) {
      this.raw = new B.Map(container);
      this.raw.centerAndZoom(point(options.center), options.zoom);
      this.raw.enableScrollWheelZoom(true);
    }
    Map.prototype.on = function (name, callback) {
      this.raw.addEventListener(name === 'complete' ? 'tilesloaded' : name, callback);
    };
    Map.prototype.setCenter = function (coords) { this.raw.panTo(point(coords)); };
    Map.prototype.setFitView = function (overlays) {
      var points = [];
      overlays.forEach(function (overlay) {
        (overlay.coords || [overlay.position]).forEach(function (coords) { points.push(point(coords)); });
      });
      if (points.length) this.raw.setViewport(points, { margins: [42, 44, 42, 44] });
    };
    Map.prototype.resize = function () { this.raw.checkResize(); };
    Map.prototype.destroy = function () { this.raw.destroy(); };

    function Marker(options) {
      var self = this;
      this.position = options.position;
      this.title = options.title;
      this.element = document.createElement('div');
      this.element.className = 'baidu-map-marker';
      this.element.title = options.title || '';
      if (options.content) this.element.appendChild(options.content);
      else {
        this.element.classList.add('baidu-map-marker-label');
        this.element.textContent = options.title || '';
      }
      this.overlay = new B.Overlay();
      this.overlay.initialize = function (map) {
        self.rawMap = map;
        map.getPanes().labelPane.appendChild(self.element);
        return self.element;
      };
      this.overlay.draw = function () {
        var pixel = self.rawMap.pointToOverlayPixel(point(self.position));
        self.element.style.left = pixel.x + 'px';
        self.element.style.top = pixel.y + 'px';
      };
      if (options.zIndex) this.setzIndex(options.zIndex);
    }
    Marker.prototype.setMap = function (map) {
      if (this.map) this.map.raw.removeOverlay(this.overlay);
      this.map = map;
      if (map) map.raw.addOverlay(this.overlay);
    };
    Marker.prototype.on = function (name, callback) { this.element.addEventListener(name, callback); };
    Marker.prototype.getTitle = function () { return this.title; };
    Marker.prototype.getPosition = function () { return this.position; };
    Marker.prototype.setPosition = function (coords) { this.position = coords; this.overlay.draw(); };
    Marker.prototype.setzIndex = function (value) { this.element.style.zIndex = value; };
    Marker.prototype.setLabel = function (label) { this.element.classList.toggle('is-selected', Boolean(label)); };

    function Polyline(options) {
      this.coords = options.path;
      this.raw = new B.Polyline(options.path.map(point), {
        strokeColor: options.strokeColor, strokeWeight: options.strokeWeight,
        strokeOpacity: options.strokeOpacity, strokeStyle: options.strokeStyle
      });
    }
    Polyline.prototype.setMap = function (map) {
      if (this.map) this.map.raw.removeOverlay(this.raw);
      this.map = map;
      if (map) map.raw.addOverlay(this.raw);
    };
    Polyline.prototype.on = function (name, callback) { this.raw.addEventListener(name, callback); };
    return { Map: Map, Marker: Marker, Polyline: Polyline };
  }
  function available(provider) { return provider === 'baidu' ? window.BMapGL && window.BMapGL.Map : window.AMap && window.AMap.Map; }
  function api(provider) { return provider === 'baidu' ? baiduApi() : window.AMap; }
  function load(config) {
    if (!config || !config.sdk_url) return Promise.reject(new Error('SDK_NOT_CONFIGURED'));
    var provider = config.provider;
    if (available(provider)) return Promise.resolve(api(provider));
    if (pending[provider]) return pending[provider];
    pending[provider] = new Promise(function (resolve, reject) {
      var settled = false;
      var script = document.createElement('script');
      var callback = '__travelBaiduReady';
      function finish(error) {
        if (settled) return;
        settled = true;
        window.clearTimeout(timer);
        if (provider === 'baidu') delete window[callback];
        if (error || !available(provider)) {
          script.remove();
          reject(error || new Error('SDK_INVALID'));
        } else resolve(api(provider));
      }
      var timer = window.setTimeout(function () { finish(new Error('SDK_LOAD_TIMEOUT')); }, 12000);
      if (provider === 'baidu') window[callback] = function () { finish(); };
      if (provider === 'amap' && config.service_ready) {
        window._AMapSecurityConfig = {
          serviceHost: new URL(config.service_host, window.location.origin).href
        };
      }
      script.src = config.sdk_url + (provider === 'baidu' ? '&callback=' + callback : '');
      script.async = true;
      script.onload = function () { if (provider === 'amap') finish(); };
      script.onerror = function () { finish(new Error('SDK_LOAD_FAILED')); };
      document.head.appendChild(script);
    });
    pending[provider].catch(function () { delete pending[provider]; });
    return pending[provider];
  }
  window.TravelMapProviders = { load: load, get: api, toBaidu: bd };
}());

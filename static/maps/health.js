/* Explicit, staff-only SDK + map readiness checks, never inferred from key presence. */
(function () {
  'use strict';
  document.querySelectorAll('[data-map-health]').forEach(function (card) {
    var button = card.querySelector('[data-health-check]');
    var label = card.querySelector('[data-health-state]');
    var note = card.querySelector('[data-health-note]');
    var canvas = card.querySelector('[data-health-canvas]');
    var token = document.querySelector('[name="csrfmiddlewaretoken"]').value;
    function post(values) {
      return fetch(card.dataset.healthUrl, {
        method: 'POST', credentials: 'same-origin', headers: {'X-CSRFToken': token},
        body: new URLSearchParams(values)
      }).then(function (response) {
        if (!response.ok) throw new Error('CHECK_REQUEST_FAILED');
        return response.json();
      });
    }
    button.addEventListener('click', function () {
      button.disabled = true;
      button.setAttribute('aria-busy', 'true');
      label.textContent = '检测中';
      note.textContent = '正在检测本浏览器能否加载地图…';
      var map, config;
      post({action: 'start'}).then(function (body) {
        config = body.config;
        return window.TravelMapProviders.load(config);
      }).then(function (api) {
        canvas.hidden = false;
        return new Promise(function (resolve, reject) {
          var timer = setTimeout(function () { reject(new Error('MAP_READY_TIMEOUT')); }, 12000);
          try {
            map = new api.Map(canvas, {center: [112.98, 28.19], zoom: 10});
            map.on('complete', function () { clearTimeout(timer); resolve(); });
          } catch (error) { clearTimeout(timer); reject(error); }
        });
      }).then(function () { return true; }, function () { return false; })
        .then(function (online) {
          if (!config) throw new Error('CONFIG_UNAVAILABLE');
          return post({state: online ? 'online' : 'failed', stamp: config.stamp});
        }).then(function (body) {
          var status = body.status;
          label.textContent = status.state_label;
          label.classList.toggle('is-online', status.online);
          label.classList.toggle('is-offline', !status.online);
          note.textContent = status.detail + ' · ' + new Date(status.checked_at).toLocaleString('zh-CN');
        }).catch(function () {
          label.textContent = '检测未完成';
          label.classList.remove('is-online');
          label.classList.add('is-offline');
          note.textContent = '未能保存检测结果，请检查配置或网络后重试。';
        }).finally(function () {
          if (map && map.destroy) map.destroy();
          canvas.hidden = true;
          button.disabled = false;
          button.removeAttribute('aria-busy');
        });
    });
  });
}());

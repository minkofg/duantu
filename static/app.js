/*
 * 展示层交互：等待反馈、锚点滚动、防误点。
 *
 * 纪律（与派发一致）：
 * - 只在**展示层**工作，不改任何业务语义、不发送额外请求、不调用外部服务；
 * - 提交反馈不阻断浏览器表单验证，也不在提交前禁用带 name/value 的提交控件
 *   （否则该字段会从表单数据集里消失，action 会丢）；
 * - 服务器错误仍由服务端渲染，这里不掩盖任何错误。
 */
(function () {
  'use strict';

  function busyOverlay() {
    var node = document.querySelector('[data-busy-overlay]');
    if (node) {
      return node;
    }
    node = document.createElement('div');
    node.className = 'busy-overlay';
    node.setAttribute('data-busy-overlay', '');
    node.setAttribute('aria-live', 'polite');
    node.innerHTML =
      '<div class="busy-card">' +
      '<div class="spinner" aria-hidden="true"></div>' +
      '<div class="busy-title" data-busy-title>正在处理…</div>' +
      '<p class="busy-text" data-busy-text>请稍候，不要重复点击或关闭页面。</p>' +
      '</div>';
    document.body.appendChild(node);
    return node;
  }

  function showBusy(title, text) {
    var node = busyOverlay();
    var titleNode = node.querySelector('[data-busy-title]');
    var textNode = node.querySelector('[data-busy-text]');
    if (titleNode && title) {
      titleNode.textContent = title;
    }
    if (textNode && text) {
      textNode.textContent = text;
    }
    node.classList.add('is-visible');
    document.documentElement.setAttribute('data-busy', '1');
  }

  function markSubmitter(form) {
    // 记住是哪个按钮触发的提交：只做视觉提示，不改 name/value，也不禁用
    var buttons = form.querySelectorAll('button[type="submit"], input[type="submit"]');
    Array.prototype.forEach.call(buttons, function (button) {
      button.classList.remove('is-submitting');
    });
    var active = form.__submitter;
    if (active && active.classList) {
      active.classList.add('is-submitting');
    }
  }

  function initFormFeedback(form) {
    if (form.getAttribute('data-busy-bound') === '1') {
      return;
    }
    form.setAttribute('data-busy-bound', '1');
    form.addEventListener('submit', function (event) {
      if (event.defaultPrevented) {
        return;
      }
      // 浏览器原生校验未通过时不会触发 submit；这里不再重复判断，避免阻断验证
      var title = form.getAttribute('data-busy-title') || '正在处理…';
      var text = form.getAttribute('data-busy-text') || '请稍候，不要重复点击或关闭页面。';
      form.__submitter = event.submitter || form.__submitter;
      markSubmitter(form);
      showBusy(title, text);
      // 关键：延后到当前任务之后再禁用，保证带 name/value 的提交控件已进入表单数据集
      var buttons = form.querySelectorAll('button[type="submit"], input[type="submit"]');
      window.setTimeout(function () {
        Array.prototype.forEach.call(buttons, function (button) {
          if (button.disabled) {
            return;
          }
          button.setAttribute('data-busy-disabled', '1');
          button.disabled = true;
        });
      }, 0);
    });
    form.addEventListener('keydown', function (event) {
      // 记住触发提交的按钮（回车提交时通常是第一个 submit）
      if (event.key === 'Enter' && event.target && event.target.tagName !== 'TEXTAREA') {
        form.__submitter = form.querySelector('button[type="submit"]');
      }
    });
    form.addEventListener('click', function (event) {
      var target = event.target;
      if (target && target.closest) {
        var button = target.closest('button[type="submit"], input[type="submit"]');
        if (button) {
          form.__submitter = button;
        }
      }
    });
    // 页面从缓存恢复时（返回按钮），把遮罩与禁用状态清掉
    window.addEventListener('pageshow', function () {
      var node = document.querySelector('[data-busy-overlay]');
      if (node) {
        node.classList.remove('is-visible');
      }
      document.documentElement.removeAttribute('data-busy');
      Array.prototype.forEach.call(
        form.querySelectorAll('[data-busy-disabled]'),
        function (button) {
          button.disabled = false;
          button.removeAttribute('data-busy-disabled');
        }
      );
    });
  }

  function initAnchors() {
    document.addEventListener('click', function (event) {
      var target = event.target;
      if (!target || !target.closest) {
        return;
      }
      var link = target.closest('a[href^="#"]');
      if (!link || event.defaultPrevented || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        return;
      }
      var id = link.getAttribute('href').slice(1);
      if (!id) {
        return;
      }
      var node = document.getElementById(id);
      if (!node) {
        return;
      }
      event.preventDefault();
      if (window.location.hash !== link.hash) window.history.pushState(null, '', link.hash);
      var reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      node.scrollIntoView({ behavior: reduced ? 'instant' : 'smooth', block: 'start' });
      node.setAttribute('tabindex', '-1');
      node.focus({ preventScroll: true });
    });
  }

  function init() {
    initAnchors();
    Array.prototype.forEach.call(document.querySelectorAll('form'), function (form) {
      // 只有明确声明需要等待反馈的表单才接管（生成/采用/发布等）
      if (form.hasAttribute('data-busy-form')) {
        initFormFeedback(form);
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();

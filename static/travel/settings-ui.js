/* Progressive enhancement for C-end scenario cards, segmented controls, switches, and dynamic order builder.
 * Every underlying form still works natively with standard HTML controls when JS is disabled.
 */
(function () {
  'use strict';

  document.documentElement.classList.add('sc-js');

  function bindPaymentModeToggle(opts) {
    var modes = opts.container.querySelectorAll(opts.modeSelector);
    if (!modes.length || !opts.amountInput) return;

    function sync(userInitiated) {
      var active = opts.container.querySelector(opts.modeSelector + ':checked');
      var mode = active ? active.getAttribute(opts.modeAttr) : (opts.defaultMode || 'paid');
      if (opts.onMode) {
        opts.onMode(mode, userInitiated);
        return;
      }
      if (mode === 'free') {
        if (opts.unknownCheckbox) {
          opts.unknownCheckbox.checked = false;
          if (opts.dispatchUnknown) opts.unknownCheckbox.dispatchEvent(new Event('change', { bubbles: true }));
        }
        if (opts.disableOnUnknown) opts.amountInput.disabled = false;
        opts.amountInput.value = '0';
      } else if (mode === 'paid') {
        if (opts.unknownCheckbox) {
          opts.unknownCheckbox.checked = false;
          if (opts.dispatchUnknown) opts.unknownCheckbox.dispatchEvent(new Event('change', { bubbles: true }));
        }
        if (opts.disableOnUnknown) opts.amountInput.disabled = false;
        if (userInitiated && opts.amountInput.value === '0') opts.amountInput.value = '';
        if (userInitiated) opts.amountInput.focus();
      } else if (mode === 'unknown') {
        if (opts.unknownCheckbox) {
          opts.unknownCheckbox.checked = true;
          if (opts.dispatchUnknown) opts.unknownCheckbox.dispatchEvent(new Event('change', { bubbles: true }));
        }
        opts.amountInput.value = '';
        if (opts.disableOnUnknown) opts.amountInput.disabled = true;
      } else {
        if (opts.unknownCheckbox) opts.unknownCheckbox.checked = false;
        opts.amountInput.value = '';
        if (opts.disableOnUnknown) opts.amountInput.disabled = false;
      }
    }

    Array.prototype.forEach.call(modes, function (radio) {
      radio.addEventListener('change', function () { sync(true); });
    });
    sync(false);
  }

  function initSupplementalReport() {
    var form = document.querySelector('[data-sc-report-form]');
    if (!form) return;

    var stageRadios = form.querySelectorAll('input[name="result"]');
    var estInput = form.querySelector('[name="estimated_leave"]');
    function syncStage() {
      var visiting = form.querySelector('#stage-visiting');
      var isVisiting = Boolean(visiting && visiting.checked);
      if (estInput) {
        estInput.disabled = !isVisiting;
        if (!isVisiting) estInput.value = '';
      }
    }
    Array.prototype.forEach.call(stageRadios, function (radio) {
      radio.addEventListener('change', syncStage);
    });
    syncStage();

    bindPaymentModeToggle({
      container: form,
      modeSelector: '[data-sc-pay-mode]',
      modeAttr: 'data-sc-pay-mode',
      amountInput: form.querySelector('[data-sc-pay-yuan]'),
      unknownCheckbox: form.querySelector('[data-sc-pay-unknown]'),
      disableOnUnknown: true,
      defaultMode: 'none'
    });

    // Optional scenario switches: keep aria-expanded synced
    Array.prototype.forEach.call(form.querySelectorAll('[data-sc-toggle-card]'), function (card) {
      var toggle = card.querySelector('[data-sc-toggle-input]');
      if (!toggle) return;
      function syncCard() {
        toggle.setAttribute('aria-expanded', String(toggle.checked));
      }
      toggle.addEventListener('change', syncCard);
      syncCard();
    });
  }

  function initCorrectionEditor() {
    var editor = document.querySelector('[data-sc-corr-editor]');
    if (!editor) return;

    function setupSubForm(formSelector, fieldInputAttr, specialFieldValue) {
      var form = editor.querySelector(formSelector);
      if (!form) return;
      var fieldRadios = form.querySelectorAll('[' + fieldInputAttr + ']');
      var timeInput = form.querySelector('[data-sc-corr-input="time"] input');
      var choiceInputs = form.querySelectorAll('[data-sc-corr-input="' + specialFieldValue + '"] input, [data-sc-corr-input="' + specialFieldValue + '"] select');

      function sync() {
        var checked = form.querySelector('[' + fieldInputAttr + ']:checked');
        var isSpecial = Boolean(checked && checked.getAttribute(fieldInputAttr) === specialFieldValue);
        if (timeInput) {
          timeInput.disabled = isSpecial;
        }
        Array.prototype.forEach.call(choiceInputs, function (el) {
          el.disabled = !isSpecial;
        });
      }
      Array.prototype.forEach.call(fieldRadios, function (radio) {
        radio.addEventListener('change', sync);
      });
      sync();
    }

    setupSubForm('.sc-corr-visit-form', 'data-sc-corr-field', 'result');
    setupSubForm('.sc-corr-rest-form', 'data-sc-corr-field', 'kind');

    // Payment editor: 3-way pill driving amount_cents
    var payForm = editor.querySelector('.sc-corr-payment-form');
    if (payForm) {
      var payInput = payForm.querySelector('[name="new_value"]');
      var payWrap = payForm.querySelector('[data-sc-corr-pay-wrap]');
      bindPaymentModeToggle({
        container: payForm,
        modeSelector: '[data-sc-corr-pay]',
        modeAttr: 'data-sc-corr-pay',
        amountInput: payInput,
        onMode: function (mode, userInitiated) {
          if (mode === 'free') {
            if (payWrap) payWrap.hidden = true;
            payInput.value = '0';
          } else if (mode === 'unknown') {
            if (payWrap) payWrap.hidden = true;
            payInput.value = '';
          } else {
            if (payWrap) payWrap.hidden = false;
            if (userInitiated && payInput.value === '0') payInput.value = '';
            if (userInitiated) payInput.focus();
          }
        }
      });
    }
  }

  function initManualOrderBuilder() {
    var builder = document.querySelector('[data-sc-order-builder]');
    if (!builder) return;
    var list = builder.querySelector('[data-sc-order-list]');
    var addBtn = builder.querySelector('[data-sc-order-add]');
    var template = builder.querySelector('[data-sc-order-template]');
    var previewForm = document.querySelector('[data-sc-preview-sync]');
    if (!list || !addBtn || !template) return;

    function syncPreviewAndIndexes() {
      var rows = list.querySelectorAll('[data-sc-order-row]');
      Array.prototype.forEach.call(rows, function (row, idx) {
        var num = row.querySelector('.sc-order-num');
        if (num) num.textContent = String(idx + 1);
        var sel = row.querySelector('select[name="order"]');
        if (sel) sel.setAttribute('aria-label', '第 ' + (idx + 1) + ' 站景点');
        var up = row.querySelector('[data-sc-order-up]');
        var down = row.querySelector('[data-sc-order-down]');
        var remove = row.querySelector('[data-sc-order-remove]');
        if (up) up.disabled = idx === 0;
        if (down) down.disabled = idx === rows.length - 1;
        if (remove) remove.disabled = rows.length <= 1 && (!sel || !sel.value);
      });
      if (previewForm) {
        var holder = previewForm.querySelector('[data-sc-preview-orders]');
        if (holder) {
          holder.innerHTML = '';
          Array.prototype.forEach.call(list.querySelectorAll('select[name="order"]'), function (sel) {
            if (!sel.value) return;
            var hidden = document.createElement('input');
            hidden.type = 'hidden';
            hidden.name = 'order';
            hidden.value = sel.value;
            holder.appendChild(hidden);
          });
        }
      }
    }

    list.addEventListener('click', function (event) {
      var up = event.target.closest('[data-sc-order-up]');
      var down = event.target.closest('[data-sc-order-down]');
      var remove = event.target.closest('[data-sc-order-remove]');
      var row = event.target.closest('[data-sc-order-row]');
      if (!row) return;
      if (up && row.previousElementSibling) {
        list.insertBefore(row, row.previousElementSibling);
        syncPreviewAndIndexes();
      } else if (down && row.nextElementSibling) {
        list.insertBefore(row.nextElementSibling, row);
        syncPreviewAndIndexes();
      } else if (remove) {
        var rows = list.querySelectorAll('[data-sc-order-row]');
        if (rows.length > 1) {
          row.remove();
        } else {
          var sel = row.querySelector('select[name="order"]');
          if (sel) sel.value = '';
        }
        syncPreviewAndIndexes();
      }
    });

    list.addEventListener('change', syncPreviewAndIndexes);

    addBtn.addEventListener('click', function () {
      var clone = template.content.cloneNode(true);
      list.appendChild(clone);
      syncPreviewAndIndexes();
      var rows = list.querySelectorAll('[data-sc-order-row]');
      var last = rows[rows.length - 1];
      last?.querySelector('select')?.focus();
    });

    function initOrderRows() {
      var rows = Array.prototype.slice.call(list.querySelectorAll('[data-sc-order-row]'));
      var hasFilled = rows.some(function (row) {
        var sel = row.querySelector('select[name="order"]');
        return Boolean(sel && sel.value);
      });
      rows.forEach(function (row, idx) {
        var sel = row.querySelector('select[name="order"]');
        var empty = !sel || !sel.value;
        if (empty && (hasFilled || idx > 0)) {
          row.remove();
        }
      });
    }

    initOrderRows();
    syncPreviewAndIndexes();
  }

  function initProfileMapCards() {
    var form = document.querySelector('[data-profile-map-preference]');
    if (!form) return;
    var select = form.elements.provider;
    var cards = form.querySelectorAll('[data-sc-provider-choice]');
    if (!select || !cards.length) return;

    function sync() {
      Array.prototype.forEach.call(cards, function (btn) {
        var active = btn.getAttribute('data-sc-provider-choice') === select.value;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-pressed', String(active));
      });
    }

    Array.prototype.forEach.call(cards, function (btn) {
      btn.addEventListener('click', function () {
        select.value = btn.getAttribute('data-sc-provider-choice');
        select.dispatchEvent(new Event('change', { bubbles: true }));
        sync();
      });
    });

    select.addEventListener('change', sync);
    sync();
  }

  function initStopPaymentChoice() {
    Array.prototype.forEach.call(document.querySelectorAll('[data-sc-stop-payment]'), function (form) {
      bindPaymentModeToggle({
        container: form,
        modeSelector: '[data-sc-stop-pay-mode]',
        modeAttr: 'data-sc-stop-pay-mode',
        amountInput: form.querySelector('[name="payment_yuan"]'),
        unknownCheckbox: form.querySelector('[data-unknown-payment]'),
        dispatchUnknown: true,
        defaultMode: 'paid'
      });
    });
  }

  function boot() {
    initSupplementalReport();
    initCorrectionEditor();
    initManualOrderBuilder();
    initProfileMapCards();
    initStopPaymentChoice();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();

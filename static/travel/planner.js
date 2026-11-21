/* Native controls for selection, mobile views and optional trip dialogs. */
(function () {
  'use strict';

  function initSelection(form) {
    const cards = [...form.querySelectorAll('[data-place-card]')];
    const origin = form.querySelector('[name=origin_code]');
    const rest = form.querySelector('#rest-enabled');
    const date = form.querySelector('[name=trip_date]');
    const filter = form.querySelector('#guided-filter');
    const tagFilter = form.querySelector('#guided-tag');
    const budget = form.querySelector('[name=budget_yuan]');
    const budgetSummary = form.querySelector('[data-plan-budget]');
    const orderFields = form.querySelector('[data-candidate-order]');
    const list = form.querySelector('#selected-place-list');
    let reservationDate = date.value;
    let renderedSelection = null;
    const preserveReference = form.hasAttribute('data-reference-order');
    let candidateOrder = orderFields ? JSON.parse(form.querySelector('#guided-selected-order').textContent) : [];
    let draggedCode;
    if (orderFields) {
      list.addEventListener('dragstart', event => {
        const row = event.target.closest('[data-selected-code]');
        if (!row || !event.target.closest('[data-drag-handle]')) return;
        draggedCode = row.dataset.selectedCode;
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', draggedCode);
        row.classList.add('is-dragging');
      });
      list.addEventListener('dragover', event => {
        const target = event.target.closest('[data-selected-code]');
        if (!draggedCode || !target) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = 'move';
        list.querySelector('.is-drop-target')?.classList.remove('is-drop-target');
        if (target.dataset.selectedCode !== draggedCode) target.classList.add('is-drop-target');
      });
      list.addEventListener('drop', event => {
        const target = event.target.closest('[data-selected-code]');
        if (!draggedCode || !target) return;
        event.preventDefault();
        const from = candidateOrder.indexOf(draggedCode);
        const to = candidateOrder.indexOf(target.dataset.selectedCode);
        if (from !== -1 && to !== -1 && from !== to) moveCandidate(from, to);
        finishDrag();
      });
      list.addEventListener('dragend', finishDrag);
    }
    function finishDrag() {
      draggedCode = undefined;
      list.querySelector('.is-dragging')?.classList.remove('is-dragging');
      list.querySelector('.is-drop-target')?.classList.remove('is-drop-target');
    }
    function moveCandidate(from, to) {
      const [code] = candidateOrder.splice(from, 1);
      candidateOrder.splice(to, 0, code);
      update();
    }
    form.addEventListener('click', event => {
      if (event.defaultPrevented || event.target.closest('a, button, input, label, select, textarea')) return;
      const choice = event.target.closest('[data-place-card]')?.querySelector('[name=candidate_codes]');
      if (choice && !choice.disabled && !window.getSelection()?.toString()) choice.click();
    });
    form.addEventListener('formdata', event => {
      if (preserveReference) return;
      event.formData.delete('candidate_codes');
      orderFields.querySelectorAll('input').forEach(field => event.formData.append('candidate_codes', field.value));
    });
    function update() {
      if (date.value !== reservationDate) {
        form.querySelectorAll('[name=reservation_codes]').forEach(input => { input.checked = false; });
        reservationDate = date.value;
      }
      const dataset = origin.selectedOptions[0]?.dataset.dataset;
      const keyword = filter.value.trim().toLowerCase();
      const tag = tagFilter.value;
      let visible = 0;
      const selected = [];
      cards.forEach(card => {
        const sameDataset = card.dataset.dataset === dataset;
        card.querySelectorAll('input').forEach(input => { input.disabled = !sameDataset; });
        const choice = card.querySelector('[name=candidate_codes]');
        const must = card.querySelector('[name=must_visit_codes]');
        const name = card.querySelector('[data-place-name]').textContent;
        const reservation = card.querySelector('.reservation-choice');
        if (reservation) {
          reservation.hidden = !choice.checked || !sameDataset;
          reservation.querySelector('input').disabled = !choice.checked || !sameDataset || !date.value;
        }
        card.hidden = !sameDataset || !name.toLowerCase().includes(keyword) || (tag && !card.dataset.tags.split('|').includes(tag));
        if (!card.hidden) visible++;
        if (choice.checked && sameDataset) selected.push({ card, choice, name, must: must.checked,
          booking: card.querySelector('[name=reservation_codes]'), requirement: card.dataset.reservation });
      });
      const activeCodes = selected.map(item => item.choice.value);
      candidateOrder = candidateOrder.filter(code => activeCodes.includes(code));
      activeCodes.filter(code => !candidateOrder.includes(code)).forEach(code => candidateOrder.push(code));
      if (!preserveReference) selected.sort((a, b) => candidateOrder.indexOf(a.choice.value) - candidateOrder.indexOf(b.choice.value));
      form.querySelector('#picker-count').textContent = visible + ' 处可选';
      form.querySelector('#picker-empty').hidden = visible !== 0;
      form.querySelector('#selected-count').textContent = selected.length + ' 处';
      form.querySelector('[data-selected-number]').textContent = String(selected.length);
      form.querySelector('#selected-empty').hidden = selected.length !== 0;
      const selection = JSON.stringify([date.value, ...selected.map(item => [item.choice.value, item.must, item.booking?.checked])]);
      if (selection !== renderedSelection) {
      const focusedBooking = document.activeElement?.dataset.selectedReservation;
      renderedSelection = selection;
      list.replaceChildren();
      if (orderFields) {
        orderFields.replaceChildren(...candidateOrder.map(code => {
          const field = document.createElement('input');
          field.type = 'hidden';
          field.value = code;
          return field;
        }));
      }
      selected.forEach((item, index) => {
        const li = document.createElement('li');
        li.dataset.selectedCode = item.choice.value;
        const number = document.createElement('b'); number.className = 'selected-index';
        if (!preserveReference) {
          number.draggable = true;
          number.dataset.dragHandle = '';
          number.title = '拖动调整顺序';
        }
        number.textContent = String(index + 1); number.setAttribute('aria-hidden', 'true');
        li.append(number);
        const info = document.createElement('div'); info.className = 'selected-place-info';
        const name = document.createElement('span'); name.className = 'selected-place-name'; name.textContent = item.name; info.append(name);
        if (item.must) { const badge = document.createElement('small'); badge.textContent = '必去'; info.append(badge); }
        if (item.booking) {
          const label = document.createElement('label'); label.className = 'selected-reservation';
          const input = document.createElement('input'); input.type = 'checkbox';
          input.dataset.selectedReservation = item.choice.value;
          input.checked = item.booking.checked; input.disabled = item.booking.disabled;
          input.setAttribute('aria-label', '确认' + item.name + '在所选日期的预约');
          input.addEventListener('change', () => {
            item.booking.checked = input.checked;
            item.booking.dispatchEvent(new Event('change', { bubbles: true }));
          });
          const text = document.createElement('small');
          text.textContent = !date.value ? '先选出游日期' : item.booking.checked ? '已按 ' + date.value + ' 预约' :
            item.requirement === 'unknown' ? '预约要求待核实' : '需确认所选日期预约';
          label.classList.toggle('is-confirmed', item.booking.checked && Boolean(date.value));
          label.append(input, text); info.append(label);
        } else {
          const label = document.createElement('small'); label.className = 'selected-no-booking';
          const unknown = item.requirement === 'unknown';
          label.classList.toggle('is-pending', unknown);
          label.textContent = unknown ? '预约资料待核实' : '无需预约'; info.append(label);
        }
        li.append(info);
        const remove = document.createElement('button'); remove.type = 'button'; remove.textContent = '×';
        remove.setAttribute('aria-label', '移除' + item.name);
        remove.addEventListener('click', () => { item.choice.checked = false; item.choice.dispatchEvent(new Event('change', { bubbles: true })); });
        if (!preserveReference) {
          [-1, 1].forEach(step => {
            const move = document.createElement('button');
            move.type = 'button';
            move.textContent = step === -1 ? '↑' : '↓';
            move.setAttribute('aria-label', (step === -1 ? '上移' : '下移') + item.name);
            move.disabled = index + step < 0 || index + step >= selected.length;
            move.addEventListener('click', () => {
              const next = index + step;
              moveCandidate(index, next);
              list.children[next]?.querySelector('button:not(:disabled)')?.focus();
            });
            li.append(move);
          });
        }
        li.append(remove); list.append(li);
      });
      if (focusedBooking) list.querySelector('[data-selected-reservation="' + CSS.escape(focusedBooking) + '"]')?.focus();
      }
      const pending = selected.filter(item => item.requirement !== 'not_required' && (!item.booking || !item.booking.checked));
      const requiredPending = pending.filter(item => item.must);
      const notice = form.querySelector('[data-selected-booking-notice]');
      if (notice) {
        const text = requiredPending.length ? requiredPending.length + ' 个必去景点尚未确认预约，请先确认或调整必去要求。' :
          pending.length ? pending.length + ' 个候选尚未确认预约，可能不会排入路线。' : '';
        notice.hidden = !text;
        if (notice.textContent !== text) notice.textContent = text;
      }
      form.querySelector('#rest-fields').hidden = !rest.checked;
      form.querySelectorAll('#rest-fields input').forEach(input => { input.disabled = !rest.checked; input.required = rest.checked && input.type !== 'hidden'; });
      budgetSummary.hidden = budget.value === '';
      budgetSummary.textContent = budget.value === '' ? '' : '单人门票预算 ' + budget.value + ' 元';
    }
    form.addEventListener('change', event => {
      const card = event.target.closest('[data-place-card]');
      if (card && event.target.name === 'must_visit_codes' && event.target.checked) card.querySelector('[name=candidate_codes]').checked = true;
      if (card && event.target.name === 'candidate_codes' && !event.target.checked) {
        card.querySelectorAll('[name=must_visit_codes], [name=reservation_codes]').forEach(input => { input.checked = false; });
      }
      update();
    });
    form.addEventListener('input', update);
    const selectionLink = form.querySelector('.mobile-selection');
    new IntersectionObserver(entries => {
      selectionLink.hidden = entries[0].isIntersecting;
    }, { rootMargin: '0px 0px -64px 0px' })
      .observe(form.querySelector('#trip-requirements'));
    update();
    const target = document.getElementById(location.hash.slice(1));
    if (target && form.contains(target) && target.matches('input, [data-place-card]')) {
      requestAnimationFrame(() => {
        if (!target.matches('input')) target.tabIndex = -1;
        target.focus({ preventScroll: true });
        target.scrollIntoView({ block: 'center' });
      });
    }
  }

  function showView(view) {
    document.querySelectorAll('[data-route-workspace]').forEach(workspace => {
      workspace.dataset.view = view;
      workspace.querySelectorAll('[data-route-view]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.routeView === view)));
    });
    requestAnimationFrame(() => window.dispatchEvent(new Event('resize')));
  }

  function openDialog(id) {
    const dialog = document.getElementById(id);
    if (dialog && !dialog.open) dialog.showModal();
    return dialog;
  }

  function initDialogs() {
    document.querySelectorAll('[data-dialog-open]').forEach(button => button.addEventListener('click', () => openDialog(button.dataset.dialogOpen)));
    document.querySelectorAll('[data-dialog-close]').forEach(button => button.addEventListener('click', () => button.closest('dialog').close()));
    document.querySelectorAll('[data-trip-action]').forEach(button => button.addEventListener('click', () => {
      const action = button.dataset.tripAction;
      const dialog = openDialog('adjust-dialog');
      if (!dialog) return;
      if (action === 'skip') {
        dialog.querySelectorAll('[name=skip_codes]').forEach(input => { input.checked = !input.disabled && input.value === button.dataset.placeCode; });
      } else if (action === 'time') {
        dialog.querySelector('[name=adjust_leave]')?.focus();
      }
    }));
    document.querySelectorAll('[data-open-on-load]').forEach(dialog => openDialog(dialog.id));
    if (location.hash === '#adjust-route') openDialog('adjust-dialog');
    document.querySelectorAll('[data-unknown-payment]').forEach(input => {
      const update = () => { const amount = input.form.querySelector('[name=payment_yuan]'); amount.disabled = input.checked; amount.required = !input.checked; };
      input.addEventListener('change', update); update();
    });
  }

  function boot() {
    document.querySelectorAll('[data-planner-form]').forEach(initSelection);
    document.querySelectorAll('[data-route-view]').forEach(button => button.addEventListener('click', () => showView(button.dataset.routeView)));
    window.addEventListener('travel:show-map', () => showView('map'));
    window.addEventListener('travel:focus-stop', event => {
      document.querySelectorAll('[data-stop-code]').forEach(card => {
        const selected = card.dataset.stopCode === event.detail.code;
        card.classList.toggle('is-highlighted', selected);
        if (selected) card.querySelector('details').open = true;
      });
      if (document.querySelector('.route-stop.is-highlighted')) showView('route');
    });
    initDialogs();
    const copyButton = document.querySelector('[data-copy-public-link]');
    if (copyButton) copyButton.addEventListener('click', async () => {
      const field = document.querySelector('[data-public-link]');
      const status = document.querySelector('[data-copy-link-status]');
      try {
        await navigator.clipboard.writeText(field.value);
        status.textContent = '链接已复制。';
      } catch {
        field.focus();
        field.select();
        status.textContent = '已选中链接，请复制。';
      }
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();
})();

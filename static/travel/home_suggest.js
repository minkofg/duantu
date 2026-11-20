(function () {
  'use strict';

  var input = document.getElementById('home-query');
  var list = document.getElementById('home-suggest-list');
  if (!input || !list) {
    return;
  }

  var suggestUrl = input.getAttribute('data-suggest-url');
  var field = input.closest('.home-search-field') || input.closest('form');
  var form = input.closest('form');
  if (!suggestUrl || !field) {
    return;
  }

  var debounceTimer = null;
  var controller = null;
  var currentItems = [];
  var activeIndex = -1;
  var lastQuery = '';

  function optionNodes() {
    return list.querySelectorAll('.home-suggest-item');
  }

  function setActive(index) {
    var nodes = optionNodes();
    activeIndex = index;
    for (var i = 0; i < nodes.length; i++) {
      var selected = i === activeIndex;
      nodes[i].setAttribute('aria-selected', selected ? 'true' : 'false');
      nodes[i].classList.toggle('is-active', selected);
    }
    if (activeIndex >= 0 && nodes[activeIndex]) {
      input.setAttribute('aria-activedescendant', nodes[activeIndex].id);
      if (nodes[activeIndex].scrollIntoView) {
        nodes[activeIndex].scrollIntoView({ block: 'nearest' });
      }
    } else {
      input.removeAttribute('aria-activedescendant');
    }
  }

  function openList() {
    list.hidden = false;
    input.setAttribute('aria-expanded', 'true');
  }

  function closeList(clearItems) {
    list.hidden = true;
    input.setAttribute('aria-expanded', 'false');
    setActive(-1);
    if (clearItems) {
      currentItems = [];
      lastQuery = '';
      list.textContent = '';
    }
  }

  function renderList(items) {
    list.textContent = '';
    activeIndex = -1;
    input.removeAttribute('aria-activedescendant');
    currentItems = Array.isArray(items) ? items : [];

    if (currentItems.length === 0) {
      var empty = document.createElement('div');
      empty.className = 'home-suggest-empty';
      empty.setAttribute('role', 'status');
      empty.textContent = '未找到匹配景点';
      list.appendChild(empty);
      openList();
      return;
    }

    for (var i = 0; i < currentItems.length; i++) {
      var item = currentItems[i] || {};
      var link = document.createElement('a');
      link.className = 'home-suggest-item';
      link.id = 'home-suggest-opt-' + i;
      link.setAttribute('role', 'option');
      link.setAttribute('aria-selected', 'false');
      link.href = item.url || '#';

      var nameSpan = document.createElement('span');
      nameSpan.className = 'home-suggest-name';
      nameSpan.textContent = item.name || '';
      link.appendChild(nameSpan);

      if (item.address) {
        var addrSpan = document.createElement('span');
        addrSpan.className = 'home-suggest-address';
        addrSpan.textContent = item.address;
        link.appendChild(addrSpan);
      }

      list.appendChild(link);
    }
    openList();
  }

  function fetchSuggest(query) {
    if (controller && typeof controller.abort === 'function') {
      controller.abort();
    }
    controller = typeof AbortController === 'function' ? new AbortController() : null;
    lastQuery = query;

    var separator = suggestUrl.indexOf('?') === -1 ? '?' : '&';
    var url = suggestUrl + separator + 'q=' + encodeURIComponent(query);
    var options = { headers: { Accept: 'application/json' } };
    if (controller) {
      options.signal = controller.signal;
    }

    fetch(url, options)
      .then(function (response) {
        if (!response.ok) {
          return null;
        }
        return response.json();
      })
      .then(function (data) {
        if (!data || input.value.trim() !== query) {
          return;
        }
        renderList(data.items || []);
      })
      .catch(function (err) {
        if (err && err.name === 'AbortError') {
          return;
        }
        closeList(false);
      });
  }

  input.addEventListener('input', function () {
    var query = input.value.trim();
    if (debounceTimer) {
      window.clearTimeout(debounceTimer);
      debounceTimer = null;
    }
    if (!query) {
      if (controller && typeof controller.abort === 'function') {
        controller.abort();
      }
      closeList(true);
      return;
    }
    debounceTimer = window.setTimeout(function () {
      fetchSuggest(query);
    }, 150);
  });

  input.addEventListener('focus', function () {
    var query = input.value.trim();
    if (query && lastQuery === query && list.children.length > 0 && list.hidden) {
      openList();
    }
  });

  input.addEventListener('keydown', function (event) {
    if (event.isComposing || event.keyCode === 229) {
      return;
    }
    if (event.key === 'Escape') {
      if (!list.hidden) {
        event.preventDefault();
        closeList(false);
      }
      return;
    }
    if (event.key === 'ArrowDown') {
      if (list.hidden && currentItems.length > 0 && input.value.trim()) {
        event.preventDefault();
        openList();
        setActive(0);
        return;
      }
      if (!list.hidden && currentItems.length > 0) {
        event.preventDefault();
        setActive((activeIndex + 1) % currentItems.length);
      }
      return;
    }
    if (event.key === 'ArrowUp') {
      if (!list.hidden && currentItems.length > 0) {
        event.preventDefault();
        setActive(activeIndex <= 0 ? currentItems.length - 1 : activeIndex - 1);
      }
      return;
    }
    if (event.key === 'Enter') {
      if (!list.hidden && activeIndex >= 0 && currentItems[activeIndex] && currentItems[activeIndex].url) {
        event.preventDefault();
        window.location.assign(currentItems[activeIndex].url);
      }
    }
  });

  document.addEventListener('pointerdown', function (event) {
    if (!field.contains(event.target)) {
      closeList(false);
    }
  });

  if (form) {
    form.addEventListener('submit', function () {
      closeList(false);
    });
  }
})();

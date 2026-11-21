/* 景点评价 & 公开路线评论共用交互增强：字数统计、编辑原地展开/收起、删除二次确认。 */
(function () {
  'use strict';

  function updateCounter(textarea, counter) {
    if (!textarea || !counter) {
      return;
    }
    var maxAttr = parseInt(textarea.getAttribute('maxlength') || '1000', 10);
    var maxLen = Number.isFinite(maxAttr) && maxAttr > 0 ? maxAttr : 1000;
    var len = (textarea.value || '').length;
    var nearThreshold = Math.floor(maxLen * 0.9);
    counter.classList.remove('is-near-limit', 'is-over-limit');
    if (len > maxLen) {
      counter.classList.add('is-over-limit');
      counter.textContent = len + ' / ' + maxLen + '（已超出字数上限）';
    } else if (len >= nearThreshold) {
      counter.classList.add('is-near-limit');
      counter.textContent = len + ' / ' + maxLen + '（接近字数上限）';
    } else {
      counter.textContent = len + ' / ' + maxLen;
    }
  }

  function bindComposer(composer) {
    var textarea = composer.querySelector('[data-review-textarea]');
    var counter = composer.querySelector('[data-review-counter]');
    if (!textarea || !counter) {
      return;
    }
    updateCounter(textarea, counter);
    textarea.addEventListener('input', function () {
      updateCounter(textarea, counter);
    });
  }

  function syncToggleButtons(card) {
    var editDetails = card.querySelector('.comment-feed-edit');
    var deleteDetails = card.querySelector('.comment-feed-delete');
    var editBtn = card.querySelector('[data-review-toggle="edit"]');
    var deleteBtn = card.querySelector('[data-review-toggle="delete"]');
    if (editBtn && editDetails) {
      editBtn.setAttribute('aria-expanded', editDetails.open ? 'true' : 'false');
    }
    if (deleteBtn && deleteDetails) {
      deleteBtn.setAttribute('aria-expanded', deleteDetails.open ? 'true' : 'false');
    }
  }

  function initCard(card) {
    var headActions = card.querySelector('[data-review-head-actions]');
    if (headActions) {
      headActions.removeAttribute('hidden');
    }

    var editDetails = card.querySelector('.comment-feed-edit');
    var deleteDetails = card.querySelector('.comment-feed-delete');
    var editBtn = card.querySelector('[data-review-toggle="edit"]');
    var deleteBtn = card.querySelector('[data-review-toggle="delete"]');

    if (editBtn && editDetails) {
      editBtn.addEventListener('click', function () {
        var nextOpen = !editDetails.open;
        if (deleteDetails) {
          deleteDetails.open = false;
        }
        editDetails.open = nextOpen;
        syncToggleButtons(card);
        if (nextOpen) {
          var textarea = editDetails.querySelector('[data-review-textarea]');
          if (textarea) {
            textarea.focus();
            var len = textarea.value.length;
            try {
              textarea.setSelectionRange(len, len);
            } catch (_err) {
              // ignore selection errors on unsupported environments
            }
          }
        }
      });
    }

    if (deleteBtn && deleteDetails) {
      deleteBtn.addEventListener('click', function () {
        var nextOpen = !deleteDetails.open;
        if (editDetails) {
          editDetails.open = false;
        }
        deleteDetails.open = nextOpen;
        syncToggleButtons(card);
      });
    }

    var cancelEditBtn = card.querySelector('[data-review-cancel="edit"]');
    if (cancelEditBtn && editDetails) {
      cancelEditBtn.addEventListener('click', function () {
        var textarea = editDetails.querySelector('[data-review-textarea]');
        var counter = editDetails.querySelector('[data-review-counter]');
        if (textarea) {
          textarea.value = textarea.defaultValue;
          updateCounter(textarea, counter);
        }
        editDetails.open = false;
        syncToggleButtons(card);
        if (editBtn) {
          editBtn.focus();
        }
      });
    }

    var cancelDeleteBtn = card.querySelector('[data-review-cancel="delete"]');
    if (cancelDeleteBtn && deleteDetails) {
      cancelDeleteBtn.addEventListener('click', function () {
        deleteDetails.open = false;
        syncToggleButtons(card);
        if (deleteBtn) {
          deleteBtn.focus();
        }
      });
    }

    [editDetails, deleteDetails].forEach(function (details) {
      if (details) {
        details.addEventListener('toggle', function () {
          syncToggleButtons(card);
        });
      }
    });
  }

  function initSection(section) {
    if (!section || section.getAttribute('data-comment-feed-bound') === '1') {
      return;
    }
    section.setAttribute('data-comment-feed-bound', '1');
    section.classList.add('is-enhanced');

    Array.prototype.forEach.call(
      section.querySelectorAll('[data-review-composer]'),
      bindComposer
    );
    Array.prototype.forEach.call(
      section.querySelectorAll('.comment-feed-card'),
      initCard
    );
  }

  function init() {
    var sections = document.querySelectorAll('[data-comment-feed], #place-reviews, #public-route-comments');
    Array.prototype.forEach.call(sections, initSection);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();

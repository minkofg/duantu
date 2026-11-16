(() => {
  "use strict";

  const consoleBody = document.querySelector(".admin-console");
  if (!consoleBody) return;

  const plural = /(公共资料修订号|兴趣标签|数据集|景点\/起点|有向路段|资料版本|公开计划版本|公开路线评论|公开路线|审核日志|生成请求|用户资料)s(?![A-Za-z0-9])/g;
  const cleanPlural = (text) => text.replace(plural, "$1").replaceAll("景点/起点", "景点与起点");

  function labelText() {
    document.title = cleanPlural(document.title);
    const regions = consoleBody.querySelectorAll(
      ".breadcrumbs, #content > h1, .fieldset-heading, .inline-heading, .module caption, " +
      "#nav-sidebar th, #content-main .module thead th, #content-main .module tr[class^='model-'] th, " +
      ".object-tools, .paginator, .messagelist li, " +
      ".actions option, .actions .question, .actions .all, .actions .action-counter, " +
      ".delete-confirmation #content ul, .delete-selected-confirmation #content ul"
    );
    for (const region of regions) {
      const walker = document.createTreeWalker(region, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        node.nodeValue = cleanPlural(node.nodeValue);
      }
    }
  }

  function fieldLabels(labels) {
    for (const [field, text] of Object.entries(labels)) {
      for (const label of consoleBody.querySelectorAll('.form-row.field-' + field + ' label, #result_list .column-' + field + ' .text a, #result_list .column-' + field + ' .text span')) {
        if (/[A-Za-z]/.test(label.textContent)) label.textContent = text + (label.tagName === 'LABEL' ? ':' : '');
      }
    }
  }

  function reviewLogPresentation() {
    if (consoleBody.matches('.model-publicrouteversion')) {
      fieldLabels({public_route: '公开路线', version_no: '版本号', created_at: '创建时间'});
    }
    if (!consoleBody.matches('.model-reviewlog')) return;
    const targetType = consoleBody.querySelector('.field-target_type .readonly')?.textContent.trim();
    fieldLabels({actor: '审核人', target_type: '对象类型', target_id: '对象编号', action: '审核动作', reason: '审核理由', before_status: '处理前状态', after_status: '处理后状态', created_at: '审核时间'});
    const labels = {public_route: '公开路线', comment: '公开评论', public_route_comment: '公开评论',
      published: '已公开', visible: '可见', hidden: targetType === 'public_route' ? '已下架' : '已隐藏', taken_down: '已下架',
      deleted: '已删除', withdrawn: '已撤回', draft: '草稿'};
    for (const field of ['target_type', 'before_status', 'after_status']) {
      for (const value of consoleBody.querySelectorAll('#result_list td.field-' + field + ', .form-row.field-' + field + ' .readonly')) {
        const code = value.textContent.trim();
        if (!labels[code]) continue;
        const text = document.createElement('span'); text.className = 'console-pill'; text.textContent = labels[code]; text.title = code;
        const raw = document.createElement('small'); raw.className = 'task-unit'; raw.textContent = ' (' + code + ')';
        value.replaceChildren(text, raw);
      }
    }
  }

  const statusColors = new Map([
    ["已公开", "is-green"], ["可见", "is-green"],
    ["已被管理员下架", "is-red"], ["已被管理员隐藏", "is-amber"],
    ["已撤回", ""], ["已删除", "is-red"], ["作者已删除", "is-red"],
  ]);

  function moderationBadges() {
    const moderationList = consoleBody.matches(".app-sharing.model-publicroute, .app-sharing.model-publicroutecomment");
    if (!moderationList) return;
    for (const cell of consoleBody.querySelectorAll("#result_list .field-status")) {
      const label = cell.textContent.trim();
      if (!statusColors.has(label)) continue;
      const badge = document.createElement("span");
      badge.className = "console-pill " + statusColors.get(label);
      badge.textContent = label;
      cell.replaceChildren(badge);
    }
  }

  function moderationShortcuts() {
    const controls = consoleBody.querySelector("[data-task-moderation]");
    const form = document.getElementById("changelist-form");
    if (!controls || !form) return;
    const native = form.querySelector(".actions");
    const select = native?.querySelector("select[name=action]");
    const submit = native?.querySelector("button[name=index]");
    if (!select || !submit) return;

    const buttons = [...controls.querySelectorAll("[data-review-action]")];
    if (!buttons.length) return;
    const selection = controls.querySelector("[data-review-selection]");
    const reason = native.querySelector('input[name="reason"]');
    if (reason) {
      reason.setAttribute("form", form.id);
      const label = reason.closest("label");
      if (label) { label.classList.add("console-review-reason"); controls.insertBefore(label, controls.querySelector(".task-moderation-buttons")); }
    }
    const across = () => native.querySelector("[name=select_across]")?.value === "1";
    const checked = () => form.querySelectorAll("input.action-select:checked").length;

    function refresh() {
      const count = checked();
      selection.textContent = across() ? "已选中所有符合筛选条件的记录" :
        count ? "已选中 " + count + " 条记录" : "请先勾选记录";
      for (const button of buttons) {
        button.disabled = !count || ![...select.options].some((option) => option.value === button.dataset.reviewAction);
      }
    }

    for (const button of buttons) {
      button.addEventListener("click", () => {
        if (button.disabled || !checked()) return;
        select.value = button.dataset.reviewAction;
        if (select.value === button.dataset.reviewAction) submit.click();
      });
    }
    const fallback = document.createElement("details");
    fallback.className = "task-native-actions";
    const summary = document.createElement("summary");
    summary.textContent = "更多审核操作";
    native.before(fallback);
    fallback.append(summary, native);
    controls.hidden = false;
    form.addEventListener("change", () => queueMicrotask(refresh));
    form.addEventListener("click", () => queueMicrotask(refresh));
    window.addEventListener("pageshow", () => queueMicrotask(refresh));
    refresh();
  }

  const jsonFields = [
    ".model-publicrouteversion .field-projection .readonly",
    ".model-publicrouteversion .field-basis .readonly",
    ".model-placeversion .field-source_metadata .readonly",
    ".model-placeversion .field-open_windows .readonly",
    ".model-placeversion .field-closure_rules .readonly",
    ".model-generationrequest .field-detail .readonly",
  ];

  // Read the already escaped value. Render tokens as text, keeping the original value available in the DOM.
  function formatJson(text) {
    const tokens = text.match(/"(?:\\.|[^"\\])*"|\{|\}|\[|\]|:|,|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null/g);
    const fragment = document.createDocumentFragment();
    let indent = 0;
    const space = () => fragment.append("\n" + "  ".repeat(Math.max(0, indent)));
    tokens.forEach((token, i) => {
      const next = tokens[i + 1];
      const previous = tokens[i - 1];
      if (token === "}" || token === "]") {
        indent--;
        if (previous !== "{" && previous !== "[") space();
      }
      if (token.startsWith('"') || /^[-\d]/.test(token) || /^(true|false|null)$/.test(token)) {
        const span = document.createElement("span");
        span.className = token.startsWith('"') ? (next === ":" ? "json-key" : "json-string") :
          (/^[-\d]/.test(token) ? "json-number" : "json-literal");
        span.textContent = token;
        fragment.append(span);
      } else {
        fragment.append(token);
      }
      if (token === "{" || token === "[") {
        indent++;
        if (next !== "}" && next !== "]") space();
      } else if (token === ",") {
        space();
      } else if (token === ":") {
        fragment.append(" ");
      }
    });
    return fragment;
  }

  function auditPanels() {
    for (const value of consoleBody.querySelectorAll(jsonFields.join(","))) {
      const raw = value.textContent.trim();
      if (!raw || raw === "-") continue;
      const panel = document.createElement("details");
      panel.className = "console-json json-drawer";
      const summary = document.createElement("summary");
      const primary = value.closest(".field-projection, .field-basis, .field-source_metadata, .field-detail");
      summary.textContent = primary ? "展开原始 JSON 溯源数据（仅供核验）" : "查看结构化数据";
      const code = document.createElement("pre");
      code.tabIndex = 0;
      try {
        const parsed = JSON.parse(raw);
        code.append(formatJson(raw));
        if (primary) {
          const highlights = auditHighlights(primary, parsed);
          if (highlights) value.after(highlights);
        }
      } catch {
        code.textContent = raw;
      }
      panel.append(summary, code);
      (value.nextElementSibling?.classList.contains("task-json-highlights") ? value.nextElementSibling : value).after(panel);
      value.classList.add("console-json-original");
      value.hidden = true;
    }
  }

  const readableStop = {
    budget_exhausted: "达到评价预算上限",
    generations_exhausted: "达到最大代数",
    wall_clock_exhausted: "达到运行时限",
    population_exhausted: "评价预算不足以完成初始种群",
  };
  const readableStrategy = {ga: "纯遗传算法", ai_ga: "AI 初始化遗传算法", ai_candidate: "AI 候选评价"};

  function auditHighlights(field, data) {
    if (!data || typeof data !== "object" || Array.isArray(data)) return null;
    let rows;
    if (field.classList.contains("field-source_metadata")) {
      const version = data.version || {};
      rows = [
        ["门票范围", version.ticket_type_scope],
        ["游览时长依据", version.visit_duration_note],
        ["开放时间", windowRange(version.open_windows)],
        ["预约说明", version.reservation_note],
        ["资料日期", version.source_date],
      ];
    } else if (field.classList.contains("field-projection")) {
      rows = [
        ["出发点", data.origin_name],
        ["路线站点", Array.isArray(data.stops) ? data.stops.map((stop) => stop?.name).filter(Boolean).join("、") : ""],
        ["出发与返程", data.depart && data.deadline ? data.depart + " – " + data.deadline : ""],
        ["标准门票", typeof data.standard_ticket_cents === "number" ? money(data.standard_ticket_cents) : ""],
        ["资料日期", data.version_date],
      ];
    } else if (field.classList.contains("field-basis")) {
      rows = [
        ["校验结论", booleanLabel(data.formally_passed, "通过", "未通过")],
        ["资料修订号", data.catalog_revision],
        ["方案版本", data.plan_version_no],
        ["引用路段", data.used_legs && typeof data.used_legs === "object" ? Object.keys(data.used_legs).length + " 条" : ""],
        ["核算时间", data.checked_at],
      ];
    } else {
      rows = [
        ["规划策略", readableStrategy[data.strategy]],
        ["停止原因", readableStop[data.stop_reason]],
        ["最终来源", readableStrategy[data.final_source] || ({ai: "AI 候选", manual: "人工编排"})[data.final_source]],
        ["是否降级", booleanLabel(data.degraded, "是", "否")],
        ["是否重放", booleanLabel(data.replayed, "是", "否")],
      ];
    }
    const values = rows.filter(([, value]) => typeof value === "number" || (typeof value === "string" && value.trim()));
    if (!values.length) return null;
    const list = document.createElement("dl");
    list.className = "task-json-highlights";
    for (const [label, value] of values) {
      const item = document.createElement("div");
      const term = document.createElement("dt");
      const description = document.createElement("dd");
      term.textContent = label;
      description.textContent = value;
      item.append(term, description);
      list.append(item);
    }
    return list;
  }

  function booleanLabel(value, yes, no) {
    return typeof value === "boolean" ? (value ? yes : no) : "";
  }

  function money(value) {
    return "¥" + (value / 100).toFixed(2);
  }

  function windowRange(windows) {
    if (!Array.isArray(windows) || !windows.length) return "";
    const display = (value) => [Math.floor(value / 3600), Math.floor((value % 3600) / 60)]
      .map((part) => String(part).padStart(2, "0")).join(":") + (value % 60 ? ":" + String(value % 60).padStart(2, "0") : "");
    return windows.filter((range) => Array.isArray(range) && range.length === 2 &&
      range.every((value) => Number.isInteger(value) && value >= 0 && value <= 86400))
      .map(([start, end]) => display(start) + " - " + display(end)).join(" · ");
  }

  function appendUnits() {
    const units = {
      "ticket_cents": money,
      "visit_duration_seconds": (value) => Number((value / 60).toFixed(2)) + " 分钟",
      "seconds": (value) => Number((value / 60).toFixed(2)) + " 分钟",
      "distance_m": (value) => (value / 1000).toFixed(2) + " km",
    };
    for (const [field, format] of Object.entries(units)) {
      const selector = ".change-form .field-" + field + " .readonly";
      for (const node of consoleBody.querySelectorAll(selector)) {
        const value = node.textContent.trim().replace(/,/g, "");
        if (!/^\d+$/.test(value)) continue;
        const suffix = document.createElement("span");
        suffix.className = "console-unit";
        suffix.textContent = "（" + format(Number(value)) + "）";
        node.append(suffix);
      }
    }
  }

  function groupPlaceFields() {
    const fieldset = consoleBody.querySelector(".model-place.change-form #place_form > div > fieldset.aligned");
    if (!fieldset) return;
    const primary = new Set(["code", "name", "kind", "summary", "tags", "is_enabled", "planning_allowed", "reference_status"]);
    const main = document.createElement("section");
    main.className = "console-form-section";
    const heading = document.createElement("h3");
    heading.textContent = "核心信息";
    main.append(heading);
    const secondary = document.createElement("details");
    secondary.className = "console-form-section task-secondary-fields";
    const summary = document.createElement("summary");
    summary.textContent = "坐标与数据集溯源";
    secondary.append(summary);
    for (const row of fieldset.querySelectorAll(":scope > .form-row")) {
      const isCore = [...primary].some((field) => row.classList.contains("field-" + field));
      (isCore ? main : secondary).append(row);
    }
    fieldset.append(main, secondary);
    if (location.pathname.endsWith("/add/") || secondary.querySelector(".errors")) secondary.open = true;
  }

  function inlineUnitHints() {
    const selector = ".model-place .tabular :is(td.field-ticket_cents,td.field-visit_duration_seconds,td.field-open_windows)";
    function update(cell) {
      if (cell.closest(".empty-form")) return;
      const field = cell.querySelector("input, textarea, p");
      if (!field) return;
      const raw = ("value" in field ? field.value : field.textContent).trim();
      let label = "";
      if (cell.classList.contains("field-open_windows")) {
        try { label = windowRange(JSON.parse(raw)); } catch { /* The existing form validates invalid JSON. */ }
      } else if (/^\d+$/.test(raw)) {
        const value = Number(raw);
        if (cell.classList.contains("field-ticket_cents")) {
          label = money(value) + " 元";
        } else {
          const minutes = Number((value / 60).toFixed(2));
          label = minutes + " 分钟" + (minutes >= 60 && minutes % 60 === 0 ? " (" + minutes / 60 + "小时)" : "");
        }
      }
      let hint = cell.querySelector(".task-inline-unit");
      if (!hint) {
        hint = document.createElement("small");
        hint.className = "task-inline-unit";
        cell.append(hint);
      }
      hint.textContent = label;
      hint.hidden = !label;
    }
    for (const cell of document.querySelectorAll(selector)) update(cell);
    consoleBody.addEventListener("input", (event) => {
      const cell = event.target.closest(selector);
      if (cell) update(cell);
    });
    consoleBody.addEventListener("formset:added", (event) => {
      for (const cell of event.target.querySelectorAll(selector)) update(cell);
    });
  }

  const columnLabels = {
    "version_no": "版本号",
    "ticket_cents": "门票（分）",
    "visit_duration_seconds": "游览时长（秒）",
    "ticket_status": "门票状态",
    "duration_status": "时长状态",
    "duration_source_kind": "时长依据",
    "window_status": "开放状态",
    "open_windows": "开放时间段",
    "requires_reservation_status": "预约资料状态",
    "rest_allowed_status": "休息资料状态",
    "closure_rules": "闭馆规则",
    "requires_reservation": "需要预约", "rest_allowed": "可安排休息",
    "source_name": "资料来源", "source_date": "来源日期",
  };

  function versionFieldLabels(row, table) {
    if (row.matches('.empty-form, .add-row')) return;
    for (const cell of row.querySelectorAll(':scope > td[class*="field-"]')) {
      if (cell.querySelector('.console-version-label')) continue;
      const fieldClass = [...cell.classList].find(name => name.startsWith('field-'));
      const field = fieldClass.slice(6);
      const text = columnLabels[field] || table.querySelector('th.column-' + field)?.textContent.trim();
      if (!text) continue;
      const control = cell.querySelector('input:not([type=hidden]), select, textarea');
      const label = document.createElement(control ? 'label' : 'span');
      label.className = 'console-version-label';
      label.textContent = control && field === 'ticket_cents' ? '门票（元）' :
        control && field === 'visit_duration_seconds' ? '游览时长（分钟）' : text;
      if (control) label.htmlFor = control.id;
      cell.prepend(label);
    }
    if (row.classList.contains('has_original') && !row.querySelector('.console-version-toggle')) {
      const original = row.querySelector('td.original');
      if (!original) return;
      const price = row.querySelector('.field-ticket_cents p')?.textContent.trim();
      const duration = row.querySelector('.field-visit_duration_seconds p')?.textContent.trim();
      const summary = document.createElement('span');
      summary.className = 'console-version-meta';
      summary.textContent = [price && /^\d+$/.test(price) ? money(Number(price)) : '票价未登记',
        duration && /^\d+$/.test(duration) ? Number((Number(duration) / 60).toFixed(2)) + ' 分钟' : '时长未登记'].join(' · ');
      const toggle = document.createElement('button');
      toggle.type = 'button';
      toggle.className = 'console-version-toggle console-editor-add';
      toggle.setAttribute('aria-controls', row.id);
      const setExpanded = expanded => {
        row.classList.toggle('is-collapsed', !expanded);
        toggle.setAttribute('aria-expanded', String(expanded));
        toggle.textContent = expanded ? '收起完整资料' : '查看完整资料';
      };
      toggle.addEventListener('click', () => setExpanded(row.classList.contains('is-collapsed')));
      original.append(summary, toggle);
      setExpanded(Boolean(row.querySelector('.errors, .errorlist')));
    }
  }

  function scrollableTables() {
    for (const region of consoleBody.querySelectorAll("#changelist-form .results, .console-analytics .table-responsive")) {
      region.tabIndex = 0;
      region.setAttribute("role", "region");
      region.setAttribute("aria-label", "数据表格，可横向滚动");
    }
    for (const table of consoleBody.querySelectorAll(".tabular.inline-related fieldset table")) {
      const scroll = document.createElement("div");
      scroll.className = "console-table-scroll console-inline-scroll";
      scroll.tabIndex = 0;
      scroll.setAttribute("role", "region");
      scroll.setAttribute("aria-label", "内联资料表，可横向滚动");
      table.before(scroll);
      scroll.append(table);
      if (consoleBody.matches('.model-place') && table.closest('#versions-group')) {
        table.classList.add('console-version-cards');
        for (const row of table.querySelectorAll('tbody > tr')) versionFieldLabels(row, table);
        consoleBody.addEventListener('formset:added', event => {
          if (table.contains(event.target)) versionFieldLabels(event.target, table);
        });
      }
      for (const [column, label] of Object.entries(columnLabels)) {
        const header = table.querySelector("th.column-" + column);
        if (!header || !/^[A-Za-z]/.test(header.textContent.trim())) continue;
        const caption = document.createElement("span");
        caption.className = "console-column-label";
        caption.textContent = label;
        header.append(caption);
      }
    }
  }

  function pairBoundaries() {
    let previous;
    for (const row of consoleBody.querySelectorAll(".console-pair-table tr[data-pair]")) {
      if (previous && row.dataset.pair !== previous) row.classList.add("console-pair-start");
      previous = row.dataset.pair;
    }
  }

  function translateSelectors() {
    const translation = new Map([
      ["Filter", "筛选"], ["Choose", "选择"], ["Remove", "移除"],
      ["Choose all", "选择全部"], ["Remove all", "移除全部"],
    ]);
    for (const control of consoleBody.querySelectorAll(".selector [title], .selector [placeholder], .selector [aria-label]")) {
      for (const attribute of ["title", "placeholder", "aria-label"]) {
        const label = control.getAttribute(attribute);
        if (translation.has(label)) control.setAttribute(attribute, translation.get(label));
      }
    }
    for (const label of consoleBody.querySelectorAll(".selector .selector-available-title .helptext")) {
      if (label.textContent.includes("by selecting")) label.textContent = "选中条目后，用中间的箭头加入。";
    }
    for (const label of consoleBody.querySelectorAll(".selector .selector-chosen-title .helptext")) {
      if (label.textContent.includes("by selecting")) label.textContent = "选中条目后，用中间的箭头移除。";
    }
    for (const button of consoleBody.querySelectorAll(".selector .selector-chooseall, .selector .selector-clearall")) {
      const label = button.firstChild;
      if (!label || label.nodeType !== Node.TEXT_NODE) continue;
      label.nodeValue = label.nodeValue.replace(/^Choose all\b/, "选择全部").replace(/^Remove all\b/, "移除全部");
    }
  }

  labelText();
  reviewLogPresentation();
  moderationBadges();
  moderationShortcuts();
  auditPanels();
  appendUnits();
  groupPlaceFields();
  scrollableTables();
  inlineUnitHints();
  pairBoundaries();
  window.addEventListener("load", translateSelectors, {once: true});
})();

(() => {
  "use strict";
  const body = document.querySelector(".admin-console");
  if (!body || !body.matches(".model-place, .model-placeversion")) return;

  const clocks = new Set(["last_entry_sod", "entry_window_start_sod", "entry_window_end_sod"]);
  const fields = new Set(["ticket_cents", "visit_duration_seconds", "open_windows", "closure_rules", ...clocks]);
  const labels = { ticket_cents: "门票", visit_duration_seconds: "游览时长" };
  const clock = value => {
    const seconds = Number(value);
    return [Math.floor(seconds / 3600), Math.floor(seconds % 3600 / 60), seconds % 60]
      .map(part => String(part).padStart(2, "0")).join(":");
  };
  const seconds = value => {
    if (!value) return null;
    const parts = value.split(":").map(Number);
    return parts[0] * 3600 + parts[1] * 60 + (parts[2] || 0);
  };
  const commit = (raw, value) => {
    raw.value = value;
    raw.dispatchEvent(new Event("input", { bubbles: true }));
    raw.dispatchEvent(new Event("change", { bubbles: true }));
  };

  function input(type, label, value = "") {
    const control = document.createElement("input");
    control.type = type;
    control.setAttribute("aria-label", label);
    control.value = value;
    return control;
  }

  function attach(raw, editor, focus) {
    focus.id = raw.id + "_human";
    for (const label of raw.labels || []) label.htmlFor = focus.id;
    const description = raw.getAttribute("aria-describedby");
    if (description) focus.setAttribute("aria-describedby", description);
    raw.after(editor);
    raw.hidden = true;
    raw.style.display = "none";
    raw.dataset.catalogEditor = "ready";
  }

  function statusControl(raw, field, editor) {
    const statusName = { ticket_cents: "ticket_status", visit_duration_seconds: "duration_status", open_windows: "window_status" }[field];
    if (!statusName) return;
    const status = document.getElementById(raw.id.replace(new RegExp(field + "$"), statusName));
    if (!status) return;
    let saved = raw.value;
    const sync = changed => {
      const known = status.value === "known";
      for (const control of editor.querySelectorAll("input, button, textarea")) control.disabled = !known;
      if (!changed) return;
      if (known) {
        commit(raw, saved);
      } else {
        saved = raw.value;
        commit(raw, field === "open_windows" ? "[]" : "");
      }
    };
    status.addEventListener("change", () => sync(true));
    sync(false);
  }

  function scalar(raw, field) {
    if (raw.value && (!/^\d+$/.test(raw.value) || (clocks.has(field) && Number(raw.value) >= 86400))) return;
    const editor = document.createElement("div");
    editor.className = "console-input-editor console-scalar-editor";
    const isClock = clocks.has(field);
    const factor = field === "ticket_cents" ? 100 : 60;
    const proxy = input(isClock ? "time" : "number", labels[field] || "时刻",
      raw.value === "" ? "" : isClock ? clock(raw.value) : field === "ticket_cents" ? (Number(raw.value) / 100).toFixed(2) : String(Number(raw.value) / 60));
    proxy.step = isClock ? "1" : field === "ticket_cents" ? "0.01" : "any";
    if (!isClock) proxy.min = "0";
    const unit = document.createElement("span");
    unit.className = "console-input-unit";
    unit.textContent = isClock ? "" : field === "ticket_cents" ? "元" : "分钟";
    editor.append(proxy, unit);
    proxy.addEventListener("input", () => {
      const value = isClock ? seconds(proxy.value) : proxy.value === "" ? null : Number(proxy.value) * factor;
      const valid = value === null || (Number.isFinite(value) && value >= 0 && Math.abs(value - Math.round(value)) < 0.000001);
      proxy.setCustomValidity(valid ? "" : field === "ticket_cents" ? "门票金额最多填写两位小数。" : "游览时长需能换算为整秒。" );
      if (valid) commit(raw, value === null ? "" : String(Math.round(value)));
    });
    attach(raw, editor, proxy);
    statusControl(raw, field, editor);
  }

  function windows(raw) {
    let value;
    try { value = raw.value.trim() ? JSON.parse(raw.value) : []; } catch { return; }
    if (!Array.isArray(value) || value.some(pair => !Array.isArray(pair) || pair.length !== 2 || pair.some(v => !Number.isInteger(v) || v < 0 || v >= 86400))) return;
    const editor = document.createElement("div");
    editor.className = "console-input-editor console-window-editor";
    const list = document.createElement("div");
    const add = document.createElement("button");
    const fieldLabels = [...(raw.labels || [])];
    add.type = "button";
    add.id = raw.id + "_add";
    add.className = "console-editor-add";
    add.textContent = "添加开放时段";
    let counter = 0;
    function update() {
      const result = [];
      let valid = true;
      for (const row of list.children) {
        const [start, end] = row.querySelectorAll("input");
        const a = seconds(start.value), b = seconds(end.value);
        start.setCustomValidity(""); end.setCustomValidity("");
        if (a === null && b === null) continue;
        if (a === null || b === null || a >= b) {
          (a === null ? start : end).setCustomValidity("请填写完整时段，结束需晚于开始。");
          valid = false;
        } else result.push([a, b]);
      }
      if (valid) commit(raw, JSON.stringify(result));
    }
    function addRow(pair) {
      counter += 1;
      const row = document.createElement("div"); row.className = "console-window-row";
      const start = input("time", "开放开始", pair ? clock(pair[0]) : "");
      const end = input("time", "开放结束", pair ? clock(pair[1]) : "");
      start.step = end.step = "1";
      start.id = raw.id + "_start_" + counter; end.id = raw.id + "_end_" + counter;
      const separator = document.createElement("span"); separator.textContent = "至";
      const remove = document.createElement("button"); remove.type = "button"; remove.className = "console-editor-remove";
      remove.textContent = "移除"; remove.setAttribute("aria-label", "移除此开放时段");
      remove.addEventListener("click", () => {
        row.remove(); update();
        const next = list.querySelector("input") || add;
        for (const label of fieldLabels) label.htmlFor = next.id;
        next.focus();
      });
      row.append(start, separator, end, remove); list.append(row);
      row.addEventListener("input", update);
      return start;
    }
    for (const pair of value) addRow(pair);
    if (!value.length) addRow();
    add.addEventListener("click", () => {
      const next = addRow();
      for (const label of fieldLabels) label.htmlFor = list.querySelector("input").id;
      next.focus();
    });
    editor.append(list, add);
    attach(raw, editor, list.querySelector("input"));
    statusControl(raw, "open_windows", editor);
  }

  function closures(raw) {
    let value;
    try { value = raw.value.trim() ? JSON.parse(raw.value) : {}; } catch { return; }
    if (!value || Array.isArray(value) || typeof value !== "object" || Object.keys(value).some(key => !["weekday_closed", "closed_dates", "note"].includes(key))) return;
    if ((value.weekday_closed && !Array.isArray(value.weekday_closed)) ||
        (value.closed_dates && !Array.isArray(value.closed_dates)) ||
        (value.note && typeof value.note !== "string")) return;
    const editor = document.createElement("div"); editor.className = "console-input-editor console-closure-editor";
    const weekdays = document.createElement("fieldset"); const legend = document.createElement("legend"); legend.textContent = "每周闭馆"; weekdays.append(legend);
    for (let day = 1; day <= 7; day++) {
      const label = document.createElement("label"); const control = input("checkbox", "周" + "一二三四五六日"[day - 1]);
      control.value = String(day); control.checked = (value.weekday_closed || []).includes(day);
      label.append(control, document.createTextNode("周" + "一二三四五六日"[day - 1])); weekdays.append(label);
    }
    const dateLabel = document.createElement("label"); dateLabel.textContent = "其他闭馆日期";
    const dates = document.createElement("textarea"); dates.rows = 2; dates.placeholder = "YYYY-MM-DD，每行一个日期";
    dates.value = (value.closed_dates || []).join("\n"); dateLabel.append(dates);
    const noteLabel = document.createElement("label"); noteLabel.textContent = "备注";
    const note = input("text", "闭馆备注", value.note || ""); noteLabel.append(note);
    editor.append(weekdays, dateLabel, noteLabel);
    editor.addEventListener("input", () => {
      const days = dates.value.split(/[\s,，]+/).filter(Boolean);
      dates.setCustomValidity(days.some(day => !/^\d{4}-\d{2}-\d{2}$/.test(day)) ? "闭馆日期请按 YYYY-MM-DD 填写。" : "");
      if (!dates.checkValidity()) return;
      const result = {};
      const checked = [...weekdays.querySelectorAll("input:checked")].map(control => Number(control.value));
      if (checked.length) result.weekday_closed = checked;
      if (days.length) result.closed_dates = [...new Set(days)];
      if (note.value.trim()) result.note = note.value.trim();
      commit(raw, JSON.stringify(result));
    });
    attach(raw, editor, weekdays.querySelector("input"));
  }

  function initialize(root) {
    for (const raw of root.querySelectorAll('input[name], textarea[name]')) {
      if (raw.type === "hidden" || raw.name.startsWith("initial-") || raw.dataset.catalogEditor || raw.closest(".empty-form")) continue;
      const field = [...fields].find(name => raw.name === name || raw.name.endsWith("-" + name));
      if (!field) continue;
      if (field === "open_windows") windows(raw);
      else if (field === "closure_rules") closures(raw);
      else scalar(raw, field);
    }
    for (const [field, label] of Object.entries(labels)) {
      for (const heading of root.querySelectorAll("th.column-" + field)) heading.textContent = label;
    }
  }
  initialize(body);
  body.addEventListener("formset:added", event => initialize(event.target));
})();

const root = document.querySelector("[data-assistant-root]") || document;
const chatSection = document.querySelector("[data-assistant-chat]");
const transcript = document.querySelector("[data-assistant-transcript]");
const headingActions = document.querySelector("[data-assistant-heading-actions]");
const composer = document.querySelector("[data-assistant-composer]");
if (transcript) transcript.scrollTop = transcript.scrollHeight;

let assistantBusy = false;
let detailsTransition;
const detailsStorageKey = `assistant_plan_details_expanded:${window.location.pathname}`;
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const mobileMedia = window.matchMedia("(max-width: 760px)");

function readDetailsExpanded() {
  try {
    const raw = window.sessionStorage.getItem(detailsStorageKey);
    if (raw === "true") return true;
    if (raw === "false") return false;
  } catch {
    // Ignore storage errors in restricted browsing contexts.
  }
  return null;
}

function writeDetailsExpanded(expanded) {
  try {
    window.sessionStorage.setItem(detailsStorageKey, String(Boolean(expanded)));
  } catch {
    // Ignore storage errors in restricted browsing contexts.
  }
}

function syncDetails(animate = false) {
  const conditionToggle = document.querySelector("[data-assistant-details-toggle]");
  const conditionDetails = document.querySelector("[data-assistant-plan-details]");
  if (!conditionToggle || !conditionDetails) return;
  const detailsLabel = conditionToggle.querySelector("[data-assistant-details-label]");
  detailsTransition?.cancel();
  if (!animate) {
    const saved = readDetailsExpanded();
    if (saved !== null) {
      conditionToggle.setAttribute("aria-expanded", String(saved));
    }
  }
  conditionToggle.hidden = !mobileMedia.matches;
  const expanded = conditionToggle.getAttribute("aria-expanded") === "true";
  const visible = !mobileMedia.matches || expanded;
  if (detailsLabel) {
    detailsLabel.textContent = expanded ? "收起条件与景点" : "查看条件与景点";
  }
  conditionDetails.inert = !visible;
  if (!animate || reducedMotion.matches) {
    conditionDetails.hidden = !visible;
    return;
  }
  conditionDetails.hidden = false;
  const height = conditionDetails.scrollHeight + "px";
  detailsTransition = conditionDetails.animate(
    visible
      ? [{ height: 0, opacity: 0 }, { height, opacity: 1 }]
      : [{ height, opacity: 1 }, { height: 0, opacity: 0 }],
    { duration: 180, easing: "ease-out" }
  );
  detailsTransition.onfinish = () => {
    conditionDetails.hidden = !visible;
  };
}

function assistantActionForms() {
  return Array.from(new Set([
    composer,
    ...document.querySelectorAll('[data-assistant-reset], .assistant-generate, .assistant-plan-card form[method="post"], .assistant-attachment form[method="post"]'),
  ].filter(Boolean)));
}

function setAssistantBusy(busy, sourceForm = null) {
  assistantBusy = busy;
  for (const form of assistantActionForms()) {
    if (busy) {
      form.setAttribute("aria-busy", "true");
    } else {
      form.removeAttribute("aria-busy");
    }
    form.querySelectorAll('button[type="submit"]').forEach((button) => {
      button.disabled = busy;
    });
  }
  document.querySelectorAll(".assistant-plan-card select").forEach((select) => {
    select.disabled = busy;
  });
  document.querySelectorAll("[data-prompt]").forEach((starter) => {
    starter.disabled = busy;
  });
  const send = composer?.querySelector('button[type="submit"]');
  if (send) {
    send.setAttribute("aria-label", busy && sourceForm === composer ? "发送中" : "发送给助手");
  }
}

function fitMessage() {
  const input = composer?.elements.message;
  if (!input) return;
  input.style.height = "auto";
  const borders = input.offsetHeight - input.clientHeight;
  input.style.height = (input.scrollHeight + borders) + "px";
}

function syncWelcomeVisibility() {
  const welcome = transcript?.querySelector("[data-assistant-welcome]");
  if (!welcome) return;
  const hasTurns = Boolean(transcript?.querySelector(".assistant-bubble-user, .assistant-reply"));
  welcome.hidden = hasTurns;
}

function showInlineError(message) {
  if (!transcript) return;
  transcript.querySelectorAll("[data-pending-turn]").forEach((node) => node.remove());
  syncWelcomeVisibility();
  const existing = transcript.querySelector(".assistant-bubble-error[data-client-error]");
  if (existing) existing.remove();
  const alert = document.createElement("p");
  alert.className = "assistant-bubble assistant-bubble-error";
  alert.setAttribute("role", "alert");
  alert.dataset.clientError = "";
  alert.textContent = message;
  transcript.append(alert);
  transcript.scrollTop = transcript.scrollHeight;
}

function applyAsyncPayload(data, sourceForm) {
  if (transcript && typeof data.transcript_html === "string") {
    transcript.innerHTML = data.transcript_html;
    transcript.scrollTop = transcript.scrollHeight;
  }
  if (headingActions && typeof data.heading_actions_html === "string") {
    headingActions.innerHTML = data.heading_actions_html;
  }
  if (chatSection && typeof data.plan_card_html === "string") {
    const existingCard = chatSection.querySelector(".assistant-plan-card");
    const trimmed = data.plan_card_html.trim();
    if (trimmed) {
      const tpl = document.createElement("template");
      tpl.innerHTML = trimmed;
      const nextCard = tpl.content.firstElementChild;
      if (nextCard) {
        if (existingCard) {
          existingCard.replaceWith(nextCard);
        } else {
          chatSection.appendChild(nextCard);
        }
      }
    } else if (existingCard) {
      existingCard.remove();
    }
    chatSection.classList.toggle("assistant-chat-split", Boolean(data.has_plan_card));
  }
  if (composer) {
    if (typeof data.request_key === "string" && composer.elements.request_key) {
      composer.elements.request_key.value = data.request_key;
    }
    if (data.draft_version !== undefined && data.draft_version !== null && composer.elements.draft_version) {
      composer.elements.draft_version.value = String(data.draft_version);
    }
    const input = composer.elements.message;
    if (input) {
      if (typeof data.message_text === "string") {
        input.value = data.message_text;
      } else if (data.ok && sourceForm === composer) {
        input.value = "";
      }
      if (typeof data.composer_placeholder === "string" && data.composer_placeholder) {
        input.placeholder = data.composer_placeholder;
      }
      fitMessage();
      if (!data.ok && sourceForm === composer) {
        input.focus({ preventScroll: true });
      }
    }
  }
  syncDetails(false);
}

async function submitAsyncForm(form, isComposer) {
  const formData = new FormData(form);
  const actionUrl = form.getAttribute("action") || window.location.href;
  setAssistantBusy(true, form);
  if (isComposer && transcript) {
    const input = form.elements.message;
    const welcome = transcript.querySelector("[data-assistant-welcome]");
    if (welcome) welcome.hidden = true;
    const user = document.createElement("p");
    user.className = "assistant-bubble assistant-bubble-user";
    user.textContent = input.value.trim();
    const status = document.createElement("p");
    status.className = "assistant-bubble-reply";
    status.setAttribute("role", "status");
    status.textContent = "正在整理…";
    user.dataset.pendingTurn = status.dataset.pendingTurn = "";
    transcript.append(user, status);
    transcript.scrollTop = transcript.scrollHeight;
  }
  let navigating = false;
  try {
    const response = await window.fetch(actionUrl, {
      method: "POST",
      body: formData,
      headers: {
        "X-Requested-With": "XMLHttpRequest",
        Accept: "application/json",
      },
      credentials: "same-origin",
    });
    const contentType = response.headers.get("content-type") || "";
    if (!contentType.includes("application/json")) {
      if (response.redirected && response.url) {
        navigating = true;
        window.location.assign(response.url);
        return;
      }
      showInlineError("页面状态已变化，请刷新后重试。");
      return;
    }
    const data = await response.json();
    if (typeof data.redirect_url === "string" && data.redirect_url) {
      navigating = true;
      window.location.assign(data.redirect_url);
      return;
    }
    applyAsyncPayload(data, form);
  } catch {
    showInlineError("网络异常，请求未能完成，请稍后重试。");
  } finally {
    if (!navigating) {
      setAssistantBusy(false);
    }
  }
}

root.addEventListener("click", (event) => {
  const starter = event.target.closest("[data-prompt]");
  if (starter && composer) {
    if (assistantBusy) return;
    const input = composer.elements.message;
    input.value = starter.dataset.prompt;
    fitMessage();
    input.focus({ preventScroll: true });
    input.setSelectionRange(input.value.length, input.value.length);
    input.scrollIntoView({
      block: "nearest",
      behavior: reducedMotion.matches ? "instant" : "smooth",
    });
    return;
  }
  const toggle = event.target.closest("[data-assistant-details-toggle]");
  if (toggle) {
    const nextExpanded = toggle.getAttribute("aria-expanded") !== "true";
    toggle.setAttribute("aria-expanded", String(nextExpanded));
    writeDetailsExpanded(nextExpanded);
    syncDetails(true);
  }
});

root.addEventListener("submit", (event) => {
  const form = event.target.closest("form");
  if (!form) return;

  if (form.matches("[data-assistant-reset]")) {
    if (assistantBusy || !window.confirm("清空本次未保存的对话和出游条件？")) {
      event.preventDefault();
      return;
    }
    setAssistantBusy(true, form);
    return;
  }

  if (form.matches(".assistant-generate, [data-assistant-adjustment] form[data-busy-form]")) {
    if (assistantBusy) {
      event.preventDefault();
      return;
    }
    setAssistantBusy(true, form);
    return;
  }

  const isComposer = form.matches("[data-assistant-composer]");
  const isAsyncAction = isComposer || form.matches(".assistant-plan-card form[data-assistant-card-action], [data-assistant-close-adjust]");
  if (!isAsyncAction) return;

  if (assistantBusy || (isComposer && !form.elements.message?.value.trim())) {
    event.preventDefault();
    return;
  }

  if (typeof window.fetch === "function" && typeof window.FormData === "function") {
    event.preventDefault();
    submitAsyncForm(form, isComposer);
    return;
  }

  setAssistantBusy(true, form);
}, true);

if (composer) {
  const input = composer.elements.message;
  const send = composer.querySelector('button[type="submit"]');
  input.addEventListener("input", fitMessage);
  window.addEventListener("resize", fitMessage);
  fitMessage();
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      if (!assistantBusy) composer.requestSubmit(send);
    }
  });
}

window.addEventListener("pageshow", () => {
  fitMessage();
  setAssistantBusy(false);
  transcript?.querySelectorAll("[data-pending-turn]").forEach((node) => node.remove());
  syncWelcomeVisibility();
  syncDetails(false);
});

mobileMedia.addEventListener("change", () => syncDetails(false));
syncDetails(false);

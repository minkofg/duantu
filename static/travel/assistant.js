const transcript = document.querySelector("[data-assistant-transcript]");
if (transcript) transcript.scrollTop = transcript.scrollHeight;

document.querySelector("[data-assistant-reset]")?.addEventListener("submit", (event) => {
  if (!window.confirm("清空本次未保存的对话和出游条件？")) event.preventDefault();
});

const composer = document.querySelector("[data-assistant-composer]");
if (composer) {
  const input = composer.elements.message;
  const send = composer.querySelector('button[type="submit"]');
  const welcome = transcript?.querySelector("[data-assistant-welcome]");
  document.querySelectorAll("[data-prompt]").forEach((starter) => {
    starter.addEventListener("click", () => {
      input.value = starter.dataset.prompt;
      input.focus();
    });
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      composer.requestSubmit(send);
    }
  });
  composer.addEventListener("submit", (event) => {
    if (!input.value.trim() || composer.getAttribute("aria-busy") === "true") {
      event.preventDefault();
      return;
    }
    composer.setAttribute("aria-busy", "true");
    send.setAttribute("aria-label", "发送中");
    if (transcript) {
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
  });
  window.addEventListener("pageshow", () => {
    composer.removeAttribute("aria-busy");
    send.setAttribute("aria-label", "发送给助手");
    transcript?.querySelectorAll("[data-pending-turn]").forEach((node) => node.remove());
    if (welcome) welcome.hidden = false;
  });
}

const conditionToggle = document.querySelector('[data-assistant-details-toggle]');
const conditionDetails = document.querySelector('[data-assistant-plan-details]');
if (conditionToggle && conditionDetails) {
  const mobile = window.matchMedia('(max-width: 760px)');
  const syncDetails = () => {
    conditionToggle.hidden = !mobile.matches;
    const expanded = conditionToggle.getAttribute('aria-expanded') === 'true';
    conditionDetails.hidden = mobile.matches && !expanded;
    conditionToggle.querySelector('[data-assistant-details-label]').textContent = expanded ? '收起条件与景点' : '查看条件与景点';
  };
  conditionToggle.addEventListener('click', () => {
    conditionToggle.setAttribute('aria-expanded', String(conditionToggle.getAttribute('aria-expanded') !== 'true'));
    syncDetails();
  });
  mobile.addEventListener('change', syncDetails);
  syncDetails();
}

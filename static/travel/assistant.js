const transcript = document.querySelector("[data-assistant-transcript]");
if (transcript) transcript.scrollTop = transcript.scrollHeight;

document.querySelector("[data-assistant-reset]")?.addEventListener("submit", (event) => {
  if (!window.confirm("清空本次未保存的对话和出游条件？")) event.preventDefault();
});

const composer = document.querySelector("[data-assistant-composer]");
const input = composer?.elements.message;
const assistantForms = Array.from(document.querySelectorAll("[data-assistant-submit]"));
const submitButtons = assistantForms.flatMap(form => Array.from(form.querySelectorAll('button[type="submit"]')));
const promptButtons = Array.from(document.querySelectorAll("[data-prompt]"));
const disabledForSubmission = new Set();
let submitting = false;

if (composer) {
  const send = composer.querySelector('button[type="submit"]');
  const welcome = transcript?.querySelector("[data-assistant-welcome]");
  function fitMessage() {
    input.style.height = "auto";
    const borders = input.offsetHeight - input.clientHeight;
    input.style.height = (input.scrollHeight + borders) + "px";
  }
  input.addEventListener("input", fitMessage);
  window.addEventListener("resize", fitMessage);
  fitMessage();
  promptButtons.forEach((starter) => {
    starter.addEventListener("click", () => {
      input.value = starter.dataset.prompt;
      fitMessage();
      input.focus({ preventScroll: true });
      input.setSelectionRange(input.value.length, input.value.length);
      input.scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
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
    fitMessage();
    composer.removeAttribute("aria-busy");
    send.setAttribute("aria-label", "发送给助手");
    transcript?.querySelectorAll("[data-pending-turn]").forEach((node) => node.remove());
    if (welcome) welcome.hidden = false;
  });
}

assistantForms.forEach(form => {
  form.addEventListener("submit", event => {
    if (submitting) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, { capture: true });
  form.addEventListener("submit", event => {
    if (event.defaultPrevented) return;
    submitting = true;
    if (input) input.readOnly = true;
    for (const button of [...submitButtons, ...promptButtons]) {
      // Keep the active submitter enabled until its name and value have been serialized.
      if (button === event.submitter || button.disabled) continue;
      button.disabled = true;
      disabledForSubmission.add(button);
    }
  });
});

window.addEventListener("pageshow", () => {
  submitting = false;
  if (input) input.readOnly = false;
  for (const button of disabledForSubmission) button.disabled = false;
  disabledForSubmission.clear();
});

const conditionToggle = document.querySelector('[data-assistant-details-toggle]');
const conditionDetails = document.querySelector('[data-assistant-plan-details]');
if (conditionToggle && conditionDetails) {
  const detailsLabel = conditionToggle.querySelector('[data-assistant-details-label]');
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  let transition;
  const mobile = window.matchMedia('(max-width: 760px)');
  const syncDetails = (animate = false) => {
    transition?.cancel();
    conditionToggle.hidden = !mobile.matches;
    const expanded = conditionToggle.getAttribute('aria-expanded') === 'true';
    const visible = !mobile.matches || expanded;
    detailsLabel.textContent = expanded ? '收起条件与景点' : '查看条件与景点';
    conditionDetails.inert = !visible;
    if (!animate || reducedMotion.matches) {
      conditionDetails.hidden = !visible;
      return;
    }
    conditionDetails.hidden = false;
    const height = conditionDetails.scrollHeight + 'px';
    transition = conditionDetails.animate(
      visible ? [{ height: 0, opacity: 0 }, { height, opacity: 1 }]
        : [{ height, opacity: 1 }, { height: 0, opacity: 0 }],
      { duration: 180, easing: 'ease-out' }
    );
    transition.onfinish = () => { conditionDetails.hidden = !visible; };
  };
  conditionToggle.addEventListener('click', () => {
    conditionToggle.setAttribute('aria-expanded', String(conditionToggle.getAttribute('aria-expanded') !== 'true'));
    syncDetails(true);
  });
  mobile.addEventListener('change', () => syncDetails());
  syncDetails();
}

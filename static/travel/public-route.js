(() => {
  const route = document.querySelector(".public-route, [data-route-workspace]");
  const panel = route?.querySelector("[data-map-panel]");
  if (!panel) return;

  const preview = panel.querySelector("[data-public-map-preview]");
  const status = panel.querySelector("[data-map-status]");
  const stops = [...route.querySelectorAll("[data-map-target]")];
  const pins = [...panel.querySelectorAll("[data-public-pin]")];
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

  function reveal(element) {
    element.scrollIntoView({ block: "nearest", behavior: reducedMotion.matches ? "instant" : "smooth" });
  }

  function syncSelection(code) {
    for (const stop of stops) {
      const selected = stop.dataset.mapTarget === code;
      stop.setAttribute("aria-pressed", String(selected));
      stop.classList.toggle("is-highlighted", selected);
      stop.closest("[data-stop-code]")?.classList.toggle("is-highlighted", selected);
    }
    for (const pin of pins) pin.setAttribute("aria-pressed", String(pin.dataset.publicPin === code));
    const selectedPin = pins.find(pin => pin.dataset.publicPin === code);
    if (preview && !preview.hidden && selectedPin) status.textContent = "已选中 " + selectedPin.dataset.pinName;
    return selectedPin;
  }

  route.addEventListener("click", event => {
    const pin = event.target.closest("[data-public-pin]");
    if (pin) {
      window.dispatchEvent(new CustomEvent("travel:focus-stop", { detail: { code: pin.dataset.publicPin } }));
      return;
    }

    const stop = event.target.closest("[data-map-target]");
    if (!stop) return;
    const selectedPin = syncSelection(stop.dataset.mapTarget);
    if (preview && !preview.hidden && selectedPin) reveal(selectedPin);
  });

  window.addEventListener("travel:focus-stop", event => {
    syncSelection(event.detail.code);
    const selected = stops.find(stop => stop.dataset.mapTarget === event.detail.code);
    if (!selected) return;
    requestAnimationFrame(() => {
      const target = selected.closest("[data-stop-code]")?.querySelector("summary") || selected;
      target.focus({ preventScroll: true });
      reveal(target);
    });
  });
})();

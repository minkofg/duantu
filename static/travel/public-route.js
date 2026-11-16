(() => {
  const route = document.querySelector(".public-route, [data-route-workspace]");
  if (!route) return;

  const panel = route.querySelector("[data-map-panel]");
  if (!panel) return;
  const preview = panel.querySelector("[data-public-map-preview]");
  const stops = [...route.querySelectorAll("[data-map-target]")];
  const pins = [...panel.querySelectorAll("[data-public-pin]")];

  function syncSelection(code) {
    for (const stop of stops) {
      const selected = stop.dataset.mapTarget === code;
      stop.setAttribute("aria-pressed", String(selected));
      stop.classList.toggle("is-highlighted", selected);
      stop.closest("[data-stop-code]")?.classList.toggle("is-highlighted", selected);
    }
    for (const pin of pins) pin.setAttribute("aria-pressed", String(pin.dataset.publicPin === code));
    const selectedPin = pins.find((pin) => pin.dataset.publicPin === code);
    if (preview && !preview.hidden && selectedPin) {
      panel.querySelector("[data-map-status]").textContent = "已选中 " + selectedPin.dataset.pinName;
    }
    return selectedPin;
  }

  route.addEventListener("click", (event) => {
    const stop = event.target.closest("[data-map-target]");
    if (stop) {
      const pin = syncSelection(stop.dataset.mapTarget);
      if (pin && !preview.hidden) {
        const position = pin.getBoundingClientRect();
        if (position.top < 100 || position.bottom > innerHeight) preview.scrollIntoView({block: "center", behavior: "instant"});
      }
    }

    const pin = event.target.closest("[data-public-pin]");
    if (pin) stops.find((item) => item.dataset.mapTarget === pin.dataset.publicPin)?.click();
  });

  window.addEventListener("travel:focus-stop", (event) => syncSelection(event.detail.code));
})();

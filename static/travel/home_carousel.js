(() => {
  const hero = document.querySelector("[data-home-carousel]");
  if (!hero) return;

  const controls = hero.querySelector(".home-carousel-controls");
  const dots = [...controls.querySelectorAll("[data-slide-url]")];
  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  const images = new Map();
  let visible = hero.querySelector(".home-background img");
  let current = 0;
  let requested = 0;
  let version = 0;
  let timer;
  let hovering = hero.matches(":hover");

  function canPlay() {
    return !motion.matches && !hovering && !hero.contains(document.activeElement) && !document.hidden;
  }

  function schedule() {
    clearTimeout(timer);
    if (canPlay()) timer = setTimeout(() => move(1, true), 7000);
  }

  function load(index) {
    if (!images.has(index)) {
      const image = new Image();
      image.alt = "";
      image.src = dots[index].dataset.slideUrl;
      images.set(index, image.decode().then(() => image).catch((error) => {
        images.delete(index);
        throw error;
      }));
    }
    return images.get(index);
  }

  async function show(index, automatic = false) {
    clearTimeout(timer);
    requested = index;
    const attempt = ++version;
    if (index === current) {
      schedule();
      return;
    }
    try {
      const image = (await load(index)).cloneNode();
      if (attempt !== version) return;
      if (automatic && !canPlay()) {
        requested = current;
        return;
      }
      const previous = visible;
      previous.after(image);
      if (!motion.matches && typeof image.animate === "function") {
        image.animate([{ opacity: 0 }, { opacity: 1 }], 360).finished.then(
          () => previous.remove(), () => previous.remove(),
        );
      } else {
        previous.remove();
      }
      visible = image;
      dots[current].removeAttribute("aria-current");
      dots[index].setAttribute("aria-current", "true");
      current = index;
    } catch {
      // Keep the last decoded background if the requested image fails.
    }
    if (attempt === version) schedule();
  }

  function move(direction, automatic) {
    show((requested + direction + dots.length) % dots.length, automatic);
  }

  dots.forEach((dot, index) => dot.addEventListener("click", () => show(index)));
  controls.querySelector("[data-carousel-prev]").addEventListener("click", () => move(-1));
  controls.querySelector("[data-carousel-next]").addEventListener("click", () => move(1));
  hero.addEventListener("pointerenter", (event) => {
    if (event.pointerType !== "touch") hovering = true;
    schedule();
  });
  hero.addEventListener("pointerleave", () => {
    hovering = false;
    schedule();
  });
  hero.addEventListener("focusin", schedule);
  hero.addEventListener("focusout", () => queueMicrotask(schedule));
  document.addEventListener("visibilitychange", schedule);
  motion.addEventListener("change", schedule);

  controls.hidden = false;
  schedule();
})();

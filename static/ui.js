// Interaction layer: drawer, suggestions, composer autosize, button ripples and
// pointer-driven 3D tilt. Purely presentational; app logic lives in app.js.
(() => {
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const finePointer = window.matchMedia("(hover: hover) and (pointer: fine)");

  function setDrawer(open) {
    const workspace = document.querySelector(".workspace");
    if (!workspace) return;
    workspace.classList.toggle("drawer-open", open);
    const scrim = document.querySelector(".drawer-scrim");
    if (scrim) scrim.hidden = !open;
    document.querySelectorAll("[data-toggle-drawer]").forEach(button => {
      button.setAttribute("aria-expanded", String(open));
    });
    if (open) document.querySelector("#settings-drawer select, #settings-drawer button")?.focus({ preventScroll: true });
  }

  function autosize(textarea) {
    if (CSS.supports("field-sizing", "content")) return;
    textarea.style.height = "auto";
    textarea.style.height = `${Math.min(textarea.scrollHeight, 220)}px`;
  }

  function addRipple(event) {
    const button = event.target.closest("button, .button");
    if (!button || button.disabled || reduceMotion.matches) return;
    const rect = button.getBoundingClientRect();
    const size = Math.max(rect.width, rect.height) * 2.2;
    const ripple = document.createElement("span");
    ripple.className = "ripple";
    ripple.style.width = ripple.style.height = `${size}px`;
    ripple.style.left = `${event.clientX - rect.left - size / 2}px`;
    ripple.style.top = `${event.clientY - rect.top - size / 2}px`;
    button.append(ripple);
    ripple.addEventListener("animationend", () => ripple.remove(), { once: true });
  }

  // Cards lean toward the pointer, with a soft highlight following it.
  function bindTilt(root = document) {
    if (!finePointer.matches) return;
    root.querySelectorAll(".suggestion, .provider-card, .auth-card, .council-consensus, .media-key-panel")
      .forEach(element => {
        if (element.dataset.tilt !== undefined) return;
        element.dataset.tilt = "";
        const maxTilt = element.matches(".suggestion") ? 9 : 4;
        let frame = 0;
        element.addEventListener("pointermove", event => {
          if (reduceMotion.matches) return;
          cancelAnimationFrame(frame);
          frame = requestAnimationFrame(() => {
            const rect = element.getBoundingClientRect();
            const x = (event.clientX - rect.left) / rect.width - .5;
            const y = (event.clientY - rect.top) / rect.height - .5;
            element.classList.add("is-tilting");
            // Individual transform properties compose with the scroll animation's
            // `transform` instead of being overridden by it.
            const angle = Math.hypot(x, y) * maxTilt * 2;
            element.style.rotate = angle ? `${(-y).toFixed(3)} ${x.toFixed(3)} 0 ${angle.toFixed(2)}deg` : "";
            element.style.translate = "0 -2px 6px";
            element.style.backgroundImage =
              `radial-gradient(420px circle at ${(x + .5) * 100}% ${(y + .5) * 100}%, rgb(139 124 255 / .14), transparent 60%), ` +
              "linear-gradient(160deg, rgb(255 255 255 / .06), rgb(255 255 255 / .015))";
          });
        });
        element.addEventListener("pointerleave", () => {
          cancelAnimationFrame(frame);
          element.classList.remove("is-tilting");
          element.style.rotate = "";
          element.style.translate = "";
          element.style.backgroundImage = "";
        });
      });
  }

  document.addEventListener("DOMContentLoaded", () => {
    document.addEventListener("pointerdown", addRipple);

    document.querySelectorAll("[data-toggle-drawer]").forEach(button => {
      button.addEventListener("click", () => {
        setDrawer(!document.querySelector(".workspace")?.classList.contains("drawer-open"));
      });
    });
    document.querySelectorAll("[data-close-drawer]").forEach(element => {
      element.addEventListener("click", () => setDrawer(false));
    });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape") setDrawer(false);
    });

    const input = document.querySelector("#chat-input");
    if (input) {
      input.addEventListener("input", () => autosize(input));
      document.querySelectorAll("[data-suggestion]").forEach(button => {
        button.addEventListener("click", () => {
          input.value = button.dataset.suggestion;
          autosize(input);
          input.focus();
        });
      });
    }

    // Close the account menu when clicking elsewhere.
    document.addEventListener("click", event => {
      document.querySelectorAll(".account-menu[open]").forEach(menu => {
        if (!menu.contains(event.target)) menu.open = false;
      });
    });

    bindTilt();
    new MutationObserver(() => bindTilt()).observe(document.body, { childList: true, subtree: true });
  });
})();

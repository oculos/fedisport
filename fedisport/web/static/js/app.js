// Small progressive enhancements. Every feature works without this file.
(function () {
  "use strict";

  // Theme switch: apply instantly, save in the background (no page reload).
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form.classList || !form.classList.contains("theme-switch")) return;
    var button = event.submitter;
    if (!button || !button.value) return;
    event.preventDefault();
    var theme = button.value;
    if (theme === "auto") {
      document.documentElement.removeAttribute("data-theme");
    } else {
      document.documentElement.setAttribute("data-theme", theme);
    }
    form.querySelectorAll("button[name=theme]").forEach(function (b) {
      b.setAttribute("aria-pressed", b === button ? "true" : "false");
    });
    var data = new FormData(form);
    data.set("theme", theme);
    fetch(form.action, {
      method: "POST",
      body: data,
      headers: { "X-Fedisport-JS": "1" },
      credentials: "same-origin",
    });
  });

  // Prefill the timezone field with the browser's zone (onboarding, settings).
  document.addEventListener("DOMContentLoaded", function () {
    var tz;
    try {
      tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    } catch (e) {
      return;
    }
    document.querySelectorAll("[data-autotz]").forEach(function (el) {
      if (!el.value || el.value === "UTC") el.value = tz;
    });
  });
})();

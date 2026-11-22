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

  // Menus (<details class="menu">): close on outside click or Escape.
  document.addEventListener("click", function (event) {
    document.querySelectorAll("details.menu[open]").forEach(function (menu) {
      if (!menu.contains(event.target)) menu.removeAttribute("open");
    });
  });
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    document.querySelectorAll("details.menu[open]").forEach(function (menu) {
      menu.removeAttribute("open");
      menu.querySelector("summary").focus();
    });
  });

  // Upload page: say what was picked.
  document.addEventListener("change", function (event) {
    var input = event.target;
    if (!input.matches || !input.matches("[data-file-input]")) return;
    var summary = input.closest("form").querySelector("[data-file-summary]");
    if (!summary) return;
    var n = input.files.length;
    summary.textContent = n === 0 ? "Pick the files your watch recorded"
      : n === 1 ? input.files[0].name : n + " files selected";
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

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
    document.querySelectorAll("details.menu[open], details.likers[open]").forEach(function (menu) {
      if (!menu.contains(event.target)) menu.removeAttribute("open");
    });
  });
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    document.querySelectorAll("details.menu[open], details.likers[open]").forEach(function (menu) {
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

  // Activity charts: one crosshair across all charts, a readout, and a dot on the map.
  function nearest(values, target, key) {
    var lo = 0, hi = values.length - 1;
    while (hi - lo > 1) {
      var mid = (lo + hi) >> 1;
      if ((key ? values[mid][0] : values[mid]) < target) lo = mid; else hi = mid;
    }
    var a = key ? values[lo][0] : values[lo], b = key ? values[hi][0] : values[hi];
    return Math.abs(a - target) <= Math.abs(b - target) ? lo : hi;
  }
  function mmss(seconds) {
    var s = Math.round(seconds), m = Math.floor(s / 60);
    return m + ":" + String(s % 60).padStart(2, "0");
  }
  function rateText(rate, v) {
    if (!v) return null;
    if (rate === "pace_km") return mmss(1000 / v) + "/km";
    if (rate === "pace_100m") return mmss(100 / v) + "/100 m";
    return (v * 3.6).toFixed(1) + " km/h";
  }
  function setupCharts(box) {
    var data;
    try { data = JSON.parse(box.getAttribute("data-charts")); } catch (e) { return; }
    var readout = box.querySelector("[data-readout]");
    var idle = readout ? readout.textContent : "";
    var hairs = box.querySelectorAll(".crosshair");
    var map = document.querySelector("svg[data-track]");
    var track = map ? JSON.parse(map.getAttribute("data-track") || "[]") : [];
    var dot = map ? map.querySelector("[data-route-dot]") : null;
    var focus = map ? map.querySelector("[data-route-focus]") : null;
    var WINDOW_KM = 0.15;  // highlight ±150 m: tells overlapping passes (out-and-back) apart

    box.querySelectorAll(".chart-axis [data-x]").forEach(function (tick) {
      tick.style.left = tick.getAttribute("data-x") + "%";
      tick.classList.add("placed");
    });

    function show(frac) {
      frac = Math.min(1, Math.max(0, frac));
      var km = frac * data.total_km;
      var i = nearest(data.d, km);
      hairs.forEach(function (h) { h.style.left = (frac * 100) + "%"; h.classList.add("on"); });
      var parts = [data.d[i].toFixed(2) + " km"];
      if (data.ele && data.ele[i] != null) parts.push(data.ele[i] + " m");
      if (data.hr && data.hr[i] != null) parts.push(data.hr[i] + " bpm");
      if (data.v) { var r = rateText(data.rate, data.v[i]); if (r) parts.push(r); }
      if (data.power && data.power[i] != null) parts.push(data.power[i] + " W");
      if (data.cad && data.cad[i] != null) parts.push(data.cad[i] + " rpm");
      if (data.temp && data.temp[i] != null) parts.push(data.temp[i] + " °C");
      if (readout) readout.textContent = parts.join(" · ");
      if (dot && track.length) {
        var inside = km >= track[0][0] && km <= track[track.length - 1][0];
        var p = inside ? track[nearest(track, km, true)] : null;
        if (inside) {
          dot.setAttribute("cx", p[1]); dot.setAttribute("cy", p[2]);
        }
        dot.classList.toggle("on", inside);  // hidden over privacy-trimmed parts
        var near = track.filter(function (t) { return Math.abs(t[0] - km) <= WINDOW_KM; });
        document.dispatchEvent(new CustomEvent("fedisport:route-focus", { detail: inside ? {
          point: [p[3], p[4]], line: near.map(function (t) { return [t[3], t[4]]; }) } : {} }));
        if (focus) {
          var pts = near;
          focus.setAttribute("d", pts.length > 1
            ? "M" + pts.map(function (t) { return t[1] + "," + t[2]; }).join(" L") : "");
          map.classList.toggle("focusing", inside);
        }
      }
    }
    function hide() {
      hairs.forEach(function (h) { h.classList.remove("on"); });
      if (dot) dot.classList.remove("on");
      if (map) map.classList.remove("focusing");
      if (focus) focus.setAttribute("d", "");
      document.dispatchEvent(new CustomEvent("fedisport:route-focus", { detail: {} }));
      if (readout) readout.textContent = idle;
    }
    box.querySelectorAll(".chart-plot").forEach(function (plot) {
      plot.addEventListener("pointermove", function (e) {
        var rect = plot.getBoundingClientRect();
        show((e.clientX - rect.left) / rect.width);
      });
      plot.addEventListener("pointerleave", hide);
    });
  }
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-charts]").forEach(setupCharts);
  });

  // Carousel (map + photos): native scroll-snap does the swiping; this adds arrows,
  // dots that follow the scroll, and arrow keys.
  function setupCarousel(box) {
    var track = box.querySelector("[data-slides]");
    var slides = track ? track.children : [];
    if (!track || slides.length < 2) return;
    var dots = box.querySelectorAll(".carousel-dots .dot");
    var prev = box.querySelector("[data-prev]"), next = box.querySelector("[data-next]");
    function index() { return Math.round(track.scrollLeft / track.clientWidth); }
    function go(i) {
      i = Math.max(0, Math.min(slides.length - 1, i));
      track.scrollTo({ left: i * track.clientWidth, behavior: "smooth" });
    }
    function sync() {
      var i = index();
      dots.forEach(function (d, k) { d.classList.toggle("on", k === i); d.setAttribute("aria-current", k === i ? "true" : "false"); });
      if (prev) prev.disabled = i === 0;
      if (next) next.disabled = i === slides.length - 1;
    }
    [prev, next].forEach(function (b) { if (b) b.hidden = false; });
    if (prev) prev.addEventListener("click", function () { go(index() - 1); });
    if (next) next.addEventListener("click", function () { go(index() + 1); });
    dots.forEach(function (d, k) {
      d.addEventListener("click", function (e) { e.preventDefault(); go(k); });  // no page jump
    });
    track.addEventListener("keydown", function (e) {
      if (e.key === "ArrowRight") { e.preventDefault(); go(index() + 1); }
      if (e.key === "ArrowLeft") { e.preventDefault(); go(index() - 1); }
    });
    var t;
    track.addEventListener("scroll", function () { clearTimeout(t); t = setTimeout(sync, 60); });
    sync();
  }
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-carousel]").forEach(setupCarousel);
  });

  // Privacy-zone suggestion: the sketch's circle follows the chosen radius.
  document.addEventListener("change", function (event) {
    var select = event.target;
    if (!select.matches || !select.matches("[data-zone-radius]")) return;
    var form = select.closest("form");
    var svg = form && form.querySelector("[data-m-per-px]");
    var circle = form && form.querySelector("[data-zone-circle]");
    if (!svg || !circle) return;
    circle.setAttribute("r", (parseFloat(select.value) / parseFloat(svg.getAttribute("data-m-per-px"))).toFixed(1));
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

// file inputs that submit their form as soon as a file is picked (profile picture)
document.addEventListener("change", function (e) {
  var input = e.target;
  if (input.matches && input.matches("input[type=file][data-autosubmit]") && input.files.length) {
    input.form.submit();
  }
});

// Admin → Domain blocks: tick all, or only the suspends / limits, in a list of suggestions
(function () {
  document.addEventListener("change", function (e) {
    var all = e.target.closest && e.target.closest("[data-select-all]");
    if (!all) return;
    var scope = all.closest("[data-select-scope]");
    scope.querySelectorAll("input[name=ids]").forEach(function (c) { c.checked = all.checked; });
  });
  document.addEventListener("click", function (e) {
    var pick = e.target.closest && e.target.closest("[data-select-only]");
    if (!pick) return;
    var want = pick.getAttribute("data-select-only");
    var scope = pick.closest("[data-select-scope]");
    scope.querySelectorAll("input[name=ids]").forEach(function (c) {
      c.checked = !!want && c.getAttribute("data-severity") === want;
    });
    var all = scope.querySelector("[data-select-all]");
    if (all) all.checked = false;
  });
})();

// Photos on the edit page are sent without leaving it (htmx): say so when that fails,
// since no new page comes to show an error (too big for the proxy, offline…).
(function () {
  function failed(e) {
    var elt = e.detail && e.detail.elt;
    var box = elt && elt.closest && elt.closest("#photos");
    if (!box) return;
    var note = box.querySelector("[data-photo-error]");
    if (!note) {
      note = document.createElement("p");
      note.className = "alert";
      note.setAttribute("role", "alert");
      note.setAttribute("data-photo-error", "");
      box.insertBefore(note, box.children[1] || null);
    }
    var status = e.detail.xhr ? e.detail.xhr.status : 0;
    note.textContent = status === 413 ? "That was too big to upload. Try fewer photos at a time."
      : status ? "That didn't work (" + status + "). Your other changes are still here: try again."
      : "Couldn't reach the server. Your changes are still here: try again when you're online.";
  }
  document.addEventListener("htmx:responseError", failed);
  document.addEventListener("htmx:sendError", failed);
})();

// Pull to refresh in the Home Screen app: Safari's own gesture isn't there once the page
// is an app, so this brings it back. Not inside maps, charts, carousels or fields, and it
// asks first when a form on the page has changes that a reload would lose.
(function () {
  "use strict";
  var standalone = window.matchMedia("(display-mode: standalone)").matches ||
    navigator.standalone === true;
  if (!standalone || !("ontouchstart" in window)) return;
  var READY = 70, MAX = 110;
  var changed = [];  // POST forms with edits not sent yet
  document.addEventListener("input", function (e) {
    var form = e.target.form || (e.target.closest && e.target.closest("form"));
    if (form && (form.method || "").toLowerCase() === "post" && changed.indexOf(form) < 0) changed.push(form);
  });
  document.addEventListener("submit", function (e) {
    changed = changed.filter(function (f) { return f !== e.target; });
  });
  function dirty() {
    return changed.some(function (f) { return document.contains(f); });
  }

  var dot = document.createElement("div");
  dot.className = "ptr";
  dot.setAttribute("aria-hidden", "true");
  document.body.appendChild(dot);
  var startY = null, pull = 0;
  function reset() {
    startY = null; pull = 0;
    dot.className = "ptr";
    dot.style.transform = "";
  }
  document.addEventListener("touchstart", function (e) {
    var t = e.target;
    if (e.touches.length !== 1 || window.scrollY > 0 || (t.closest && t.closest(
      "input, textarea, select, [data-slides], .chart-plot, .maplibregl-map, svg[data-track], [data-no-pull]"))) {
      startY = null;
      return;
    }
    startY = e.touches[0].clientY;
    pull = 0;
  }, { passive: true });
  document.addEventListener("touchmove", function (e) {
    if (startY === null) return;
    var dy = e.touches[0].clientY - startY;
    if (dy <= 0 || window.scrollY > 0) { pull = 0; dot.className = "ptr"; dot.style.transform = ""; return; }
    pull = Math.min(MAX, dy * 0.5);
    dot.className = "ptr ptr-on" + (pull >= READY ? " ptr-ready" : "");
    dot.style.transform = "translate(-50%, " + pull + "px) rotate(" + (pull * 3) + "deg)";
  }, { passive: true });
  document.addEventListener("touchend", function () {
    if (startY === null) return;
    var go = pull >= READY;
    if (go && dirty() && !window.confirm("Reload the page? Changes you haven't saved will be lost.")) go = false;
    if (go) {
      dot.className = "ptr ptr-on ptr-ready ptr-loading";
      dot.style.transform = "translate(-50%, " + READY + "px)";
      startY = null;
      window.location.reload();
    } else {
      reset();
    }
  });
  document.addEventListener("touchcancel", reset);
})();

// The home-screen app and its notifications (web/push.py, static/js/sw.js).
(function () {
  "use strict";
  if (!("serviceWorker" in navigator)) return;
  navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(function () {});

  // the app icon's badge follows the unread count of the page just loaded
  var unread = document.body.getAttribute("data-unread");
  if (unread !== null && navigator.setAppBadge) {
    var n = parseInt(unread, 10) || 0;
    (n > 0 ? navigator.setAppBadge(n) : navigator.clearAppBadge()).catch(function () {});
  }

  var section = document.getElementById("push");
  if (!section) return;
  var status = section.querySelector("[data-push-status]");
  var actions = section.querySelector("[data-push-actions]");
  function el(sel) { return section.querySelector(sel); }
  function button(name) { return el('[data-push="' + name + '"]'); }
  function say(text) { status.textContent = text; status.hidden = !text; }

  var standalone = window.matchMedia("(display-mode: standalone)").matches ||
    navigator.standalone === true;
  var ios = /iPhone|iPad|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  if (!("PushManager" in window) || !("Notification" in window)) {
    // Safari on iPhone offers push only to the Home Screen app
    el(ios && !standalone ? "[data-push-ios]" : "[data-push-unsupported]").hidden = false;
    return;
  }

  function key() {
    var b64 = section.getAttribute("data-key").replace(/-/g, "+").replace(/_/g, "/");
    var raw = atob(b64 + "===".slice((b64.length + 3) % 4));
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }

  function post(path, sub) {
    var data = new FormData();
    data.set("csrf", section.getAttribute("data-csrf"));
    data.set("endpoint", sub.endpoint);
    var keys = sub.toJSON().keys || {};
    if (path === "/push/subscribe") {
      data.set("p256dh", keys.p256dh || "");
      data.set("auth", keys.auth || "");
    }
    return fetch(path, {
      method: "POST", body: data, credentials: "same-origin",
      headers: { "X-Fedisport-JS": "1" },
    }).then(function (r) {
      if (r.ok) return r;
      return r.text().then(function (t) { throw new Error(t || "Something went wrong"); });
    });
  }

  function current() {
    return navigator.serviceWorker.ready.then(function (reg) {
      return reg.pushManager.getSubscription().then(function (sub) {
        return { reg: reg, sub: sub };
      });
    });
  }

  function show(on) {
    actions.hidden = false;
    button("on").hidden = on;
    button("test").hidden = !on;
    button("off").hidden = !on;
    if (Notification.permission === "denied") {
      say("Notifications are blocked for this site. Allow them in your browser's or phone's settings, then come back.");
      button("on").hidden = true;
    } else {
      say(on ? "On for this device." : "");
    }
  }

  function fail(e) { say(e && e.message ? e.message : "That didn't work"); }

  // what this browser has; one it has is told to the server again (keys may have changed)
  current().then(function (s) {
    if (s.sub && Notification.permission === "granted") {
      return post("/push/subscribe", s.sub).then(function () { show(true); });
    }
    show(false);
  }).catch(fail);

  button("on").addEventListener("click", function () {
    // asked first, straight from the tap: Safari wants the prompt tied to it
    Notification.requestPermission().then(function (p) {
      if (p !== "granted") { show(false); throw new Error(p === "denied" ? "" : "Not allowed"); }
      return current();
    }).then(function (s) {
      return s.sub || s.reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key() });
    }).then(function (sub) {
      return post("/push/subscribe", sub);
    }).then(function () { show(true); }).catch(function (e) { if (e && e.message) fail(e); });
  });

  button("test").addEventListener("click", function () {
    say("Sending…");
    current().then(function (s) {
      if (!s.sub) throw new Error("This device isn't set up for notifications");
      return post("/push/test", s.sub);
    }).then(function () { say("Sent. It should show in a few seconds."); }).catch(fail);
  });

  button("off").addEventListener("click", function () {
    current().then(function (s) {
      if (!s.sub) return null;
      return post("/push/unsubscribe", s.sub).then(function () { return s.sub.unsubscribe(); });
    }).then(function () { show(false); say("Off for this device."); }).catch(fail);
  });
})();

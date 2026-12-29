// Fedisport's service worker: shows pushed notifications, opens the page they're about,
// and keeps the app icon's badge. It caches nothing: every page still comes from the
// server, as in a browser tab.
"use strict";

self.addEventListener("install", function () {
  self.skipWaiting();
});

self.addEventListener("activate", function (event) {
  event.waitUntil(self.clients.claim());
});

function setBadge(n) {
  var nav = self.navigator;
  if (typeof n !== "number" || !nav.setAppBadge) return Promise.resolve();
  return (n > 0 ? nav.setAppBadge(n) : nav.clearAppBadge()).catch(function () {});
}

self.addEventListener("push", function (event) {
  var data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (e) {
    data = {};
  }
  var shown = self.registration.showNotification(data.title || "Fedisport", {
    body: data.body || "",
    tag: data.tag || undefined,
    icon: "/brand/icon-192.png",
    data: { url: data.url || "/notifications" },
  });
  event.waitUntil(Promise.all([shown, setBadge(data.unread)]));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var url = new URL((event.notification.data || {}).url || "/notifications", self.location.origin);
  if (url.origin !== self.location.origin) return;
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (list) {
      for (var i = 0; i < list.length; i++) {
        var c = list[i];
        if (c.url.indexOf(self.location.origin) === 0 && "focus" in c) {
          return c.focus().then(function (w) {
            return w && "navigate" in w ? w.navigate(url.href) : null;
          }).catch(function () {
            return self.clients.openWindow(url.href);
          });
        }
      }
      return self.clients.openWindow(url.href);
    })
  );
});

"use strict";
// Service worker for the installable phone app.  It only ever caches the static app shell below.
// Nothing under /api/ is intercepted or stored, no write (POST) is touched, and every page request goes to the
// network first: a stale kill-switch state, P&L or position list must never be shown from a cache.
const VERSION = "v11";
const CACHE = "bot-shell-" + VERSION;
const SHELL = ["/static/tokens.css", "/static/style.css", "/static/components.css", "/static/shell.css", "/static/components.js", "/static/shell.js", "/static/i18n.js", "/static/msg-en.json", "/static/easy.js", "/static/app.js", "/static/offline.html", "/static/icon-192.png", "/static/logo.svg"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((shell) => shell.addAll(SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || url.pathname.startsWith("/api/")) return;
  if (request.mode === "navigate") {
    event.respondWith(fetch(request).catch(() => caches.match("/static/offline.html")));
    return;
  }
  if (SHELL.includes(url.pathname)) {
    event.respondWith(
      fetch(request)
        .then((response) => {
          if (!response.ok) return caches.match(request).then((kept) => kept || response);  // never keep a refusal
          const copy = response.clone();
          caches.open(CACHE).then((shell) => shell.put(request, copy));
          return response;
        })
        .catch(() => caches.match(request)),
    );
  }
});

// Service worker: cache-first for /static/ only. Pages and data are always fetched from the
// network (financial data must never come stale out of a cache).
"use strict";
const CACHE = "stashbot-static-v2";
// Own assets carry a content hash in the URL (?v=…), so a cached copy is never stale.

self.addEventListener("install", (event) => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/vault")) return; // vault: never cached, never intercepted
  if (!url.pathname.startsWith("/static/")) return; // network only
  event.respondWith(
    caches.open(CACHE).then(async (cache) => {
      const hit = await cache.match(event.request);
      if (hit) return hit;
      const response = await fetch(event.request);
      if (response.ok) cache.put(event.request, response.clone());
      return response;
    })
  );
});

// VIRA web app service worker (served at /sw.js so it covers the whole site).
// - Makes the web app installable on phones and desktops.
// - Keeps the app's own files (libraries, icons) on the device so it opens fast.
// - Shows /offline when there's no connection.
// Nothing personal is cached: chats, sign-in and flipbooks (/api, /auth, /flipbook) always go to the server.
const VERSION = "vira-pwa-v5";   // raise when the files below change
const SHELL = [
  "/offline",
  "/static/vendor/adaptivecards.min.js",
  "/static/vendor/markdown-it.min.js",
  "/static/pwa/icon-192.png",
  "/static/pwa/icon-512.png",
  "/static/pwa/favicon-32.png",
  "/static/brand/vira-sad.png",
  "/static/js/vira-ui.js?v=5",
];

self.addEventListener("install", event => {
  event.waitUntil(caches.open(VERSION).then(cache => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== VERSION).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", event => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== location.origin) return;
  if (/^\/(api|auth|flipbook)\//.test(url.pathname)) return;   // always live, never cached

  if (request.mode === "navigate") {                             // pages: live, or the offline page
    event.respondWith(fetch(request).catch(() => caches.match("/offline")));
    return;
  }
  if (url.pathname.startsWith("/static/js/")) {                  // VIRA's own scripts: always the latest, the stored copy only offline
    event.respondWith(fetch(request).then(resp => { if (resp.ok) caches.open(VERSION).then(c => c.put(request, resp.clone())); return resp; })
                                     .catch(() => caches.match(request)));
    return;
  }
  if (url.pathname.startsWith("/static/")) {                     // libraries, icons, pictures: from the device, refreshed in the background
    event.respondWith(caches.open(VERSION).then(async cache => {
      const cached = await cache.match(request);
      const fresh = fetch(request).then(resp => { if (resp.ok) cache.put(request, resp.clone()); return resp; }).catch(() => cached);
      return cached || fresh;
    }));
  }
});

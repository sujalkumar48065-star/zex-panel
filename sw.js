const ZEX_CACHE = 'zex-cloud-v20261130d';
const SHELL = [
  '/dashboard.html',
  '/assets/app.css?v=20261130d',
  '/assets/light.css?v=20261130d',
  '/assets/polish.css?v=20261130d',
  '/assets/core.js?v=20261130d',
  '/assets/views.js?v=20261130d',
  '/assets/api.js?v=20261130d',
  '/assets/enhance.js?v=20261130d',
  '/assets/app.js?v=20261130d',
  '/assets/icon.svg',
  '/manifest.webmanifest'
];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(ZEX_CACHE).then((cache) => cache.addAll(SHELL)).catch(() => {}).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== ZEX_CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/') || url.pathname === '/login.html') return;

  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(ZEX_CACHE).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req).then((hit) => hit || caches.match('/dashboard.html')))
  );
});
